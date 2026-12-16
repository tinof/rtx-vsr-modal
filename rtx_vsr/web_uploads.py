"""The upload-in-parts routes and the Volume I/O behind them.

Only the single-input CPU joiner mounts the jobs Volume. The concurrent web routes
use its API. FastAPI is imported inside `add_upload_routes`, because the local client
venv has no FastAPI and `import modal_app` must keep working there.
"""

# No `from __future__ import annotations`: the routes import FastAPI inside
# `add_upload_routes`, so a string annotation "Request" cannot be resolved from the
# module globals, and FastAPI then reads `request` as a required query field (422).

import asyncio
import json
import shutil
import tempfile
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from itertools import islice
from typing import Any

import modal

from rtx_vsr.config import JOBS_DIR
from rtx_vsr.uploads import (
    PART_SIZE,
    check_complete,
    check_upload,
    expected_part_size,
    meta_path,
    part_count,
    part_index,
    part_path,
    upload_dir,
    valid_upload_id,
)


async def remove_if_present(volume: Any, path: str) -> None:
    """Remove a Volume path; a path that is already gone is not an error.

    The Volume API reports a missing path as `InvalidError: No such file or directory.`
    (seen on the bench 2026-12-15), not as `NotFoundError` or `FileNotFoundError`.
    """
    try:
        await volume.remove_file.aio(path, recursive=True)
    except (FileNotFoundError, modal.exception.NotFoundError):
        return
    except modal.exception.InvalidError as exc:
        if "no such file" not in str(exc).lower():
            raise


async def read_upload(volume: Any, upload_id: str) -> tuple[dict, dict[int, int]]:
    """The upload's meta.json and its stored parts as {index: size}.

    Raises FileNotFoundError for an unknown or malformed upload id.
    """
    if not valid_upload_id(upload_id):
        raise FileNotFoundError(upload_id)
    try:
        raw = b"".join([chunk async for chunk in volume.read_file.aio(meta_path(upload_id))])
        entries = await volume.listdir.aio(upload_dir(upload_id))
    except modal.exception.NotFoundError as exc:
        raise FileNotFoundError(upload_id) from exc
    listing: dict[int, int] = {}
    for entry in entries:
        index = part_index(entry.path)
        if index is not None:
            listing[index] = entry.size
    return json.loads(raw), listing


async def assemble_upload(volume: Any, upload_id: str, remote_input: str) -> int:
    """Publish a complete input before retiring the parts, even across preemption."""
    if not valid_upload_id(upload_id):
        raise FileNotFoundError(upload_id)
    started = time.monotonic()
    await volume.reload.aio()
    target = JOBS_DIR / remote_input.lstrip("/")
    source = JOBS_DIR / upload_dir(upload_id).lstrip("/")
    if not target.is_file():
        meta = json.loads((source / "meta.json").read_bytes())
        size, part_size = int(meta["size"]), int(meta["part_size"])
        listing = {
            index: path.stat().st_size
            for path in source.iterdir()
            if (index := part_index(path.name)) is not None
        }
        check_complete(listing, size, part_size)
        target.parent.mkdir(parents=True, exist_ok=True)
        # Background commits can expose a partial copy. Only reuse the final name.
        staging = target.with_name(".joining")
        # Overlap mount reads, keeping at most four 128 MiB parts in memory.
        # A single writer drains futures in index order even if reads finish out of order.
        parts = iter(
            JOBS_DIR / part_path(upload_id, i).lstrip("/")
            for i in range(part_count(size, part_size))
        )
        with ThreadPoolExecutor(max_workers=4) as pool, staging.open("wb") as out:
            pending = deque(pool.submit(part.read_bytes) for part in islice(parts, 4))
            while pending:
                with BytesIO(await asyncio.wrap_future(pending.popleft())) as stream:
                    shutil.copyfileobj(stream, out, length=4 * 1024**2)
                await asyncio.sleep(0)  # allow cancellation between parts
                if (part := next(parts, None)) is not None:
                    pending.append(pool.submit(part.read_bytes))
        written = staging.stat().st_size
        if written != size:
            raise RuntimeError(f"Upload {upload_id} joined to {written} bytes, expected {size}.")
        staging.replace(target)
        await volume.commit.aio()
    if source.exists():
        shutil.rmtree(source)
        await volume.commit.aio()
    size = target.stat().st_size
    print(f"Upload {upload_id} ready: {size} bytes in {time.monotonic() - started:.2f}s")
    return size


def add_upload_routes(web_app: Any, volume: Any) -> None:
    """Register POST /uploads, PUT /uploads/{id}/parts/{index} and GET /uploads/{id}."""
    from fastapi import Form, HTTPException, Request

    async def _known(upload_id: str) -> tuple[dict, dict[int, int]]:
        try:
            return await read_upload(volume, upload_id)
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="Unknown upload_id.") from None

    @web_app.post("/uploads", status_code=201)
    async def create_upload(filename: str = Form(...), size: int = Form(...)):
        try:
            name = check_upload(filename, size)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        upload_id = uuid.uuid4().hex
        meta = {"filename": name, "size": size, "part_size": PART_SIZE}
        async with volume.batch_upload.aio() as batch:
            batch.put_file(BytesIO(json.dumps(meta).encode()), meta_path(upload_id))
        return {"upload_id": upload_id, "part_size": PART_SIZE}

    @web_app.put("/uploads/{upload_id}/parts/{index}")
    async def put_part(upload_id: str, index: int, request: Request):
        meta, _ = await _known(upload_id)
        try:
            expected = expected_part_size(int(meta["size"]), index, int(meta["part_size"]))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        declared = request.headers.get("content-length")
        if declared is not None and declared != str(expected):
            raise HTTPException(
                status_code=400,
                detail=f"part {index} must be {expected} bytes, got Content-Length {declared}.",
            )
        # Spool to local disk, then commit the part in one batch: a part is either fully
        # stored or absent, and force=True lets a retried PUT overwrite the same part.
        with tempfile.NamedTemporaryFile(prefix="rtx-part-") as spool:
            received = 0
            async for chunk in request.stream():
                received += len(chunk)
                if received > expected:
                    raise HTTPException(
                        status_code=400, detail=f"part {index} is longer than {expected} bytes."
                    )
                spool.write(chunk)
            if received != expected:
                raise HTTPException(
                    status_code=400,
                    detail=f"part {index} must be {expected} bytes, got {received}.",
                )
            spool.flush()
            async with volume.batch_upload.aio(force=True) as batch:
                batch.put_file(spool.name, part_path(upload_id, index))
        return {"index": index, "size": received}

    @web_app.get("/uploads/{upload_id}")
    async def upload_status(upload_id: str):
        meta, listing = await _known(upload_id)
        return {
            "filename": meta["filename"],
            "size": meta["size"],
            "part_size": meta["part_size"],
            "parts": {str(index): size for index, size in sorted(listing.items())},
        }


async def earlier_submit(submits: Any, upload_id: str) -> dict | None:
    """The call an earlier `POST /upscale` started from this upload, if it got one.

    A reservation without a call id means another request is spawning it right now;
    wait a moment for it rather than starting a second GPU job.
    """
    for _ in range(10):
        earlier = await submits.get.aio(upload_id)
        if not earlier or earlier.get("call_id"):
            return earlier or None
        await asyncio.sleep(0.5)
    return None


async def submit_once(
    submits: Any, upload_id: str, job_id: str, spawn: Callable[[], Awaitable[Any]]
) -> dict | None:
    """Start one job for an upload, however often it is submitted.

    Reserves the upload id in `submits` (a modal.Dict) before spawning, so racing replays
    start one job, and returns the first answer to every replay. None means another
    request holds the reservation but has no call id yet (the caller answers 409).
    """
    if not await submits.put.aio(upload_id, {"job_id": job_id}, skip_if_exists=True):
        return await earlier_submit(submits, upload_id)
    try:
        call = await spawn()
    except BaseException:
        # Nothing started: free the upload so the caller's retry can submit it.
        await submits.pop.aio(upload_id, None)
        raise
    answer = {"call_id": call.object_id, "job_id": job_id}
    for attempt in range(3):  # a lost answer would leave replays without the call
        try:
            await submits.put.aio(upload_id, answer)
            break
        except Exception:
            if attempt == 2:
                raise
            await asyncio.sleep(1)
    return answer
