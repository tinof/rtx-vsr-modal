"""Uploads in parts: names and size rules, with no Modal or FastAPI import.

A single multipart POST hits Modal's web limits on a long video: a request body is capped
at 4 GiB and a request at 150 s. So a client may instead create an upload, PUT it in fixed
parts of PART_SIZE bytes, and submit the upload id. Each part is committed to the jobs
Volume on its own, so a retried PUT overwrites the same part and a client that lost its
connection asks which parts are stored and sends only the missing ones.

Layout on the jobs Volume::

    /uploads/<upload_id>/meta.json     {"filename", "size", "part_size"}
    /uploads/<upload_id>/part-00000    exactly part_size bytes
    /uploads/<upload_id>/part-00001    ... the last part holds the remainder
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath

# 128 MiB keeps one PUT under Modal's 150 s request limit down to about 1 MB/s.
PART_SIZE = 128 * 1024 * 1024
UPLOAD_MAX_BYTES = 64 * 1024**3
UPLOADS_ROOT = "/uploads"

_UPLOAD_ID = re.compile(r"[0-9a-f]{32}")
_PART_NAME = re.compile(r"part-(\d{5})")


def valid_upload_id(upload_id: str) -> bool:
    """True for a 32-digit lowercase hex id, the only shape the server hands out."""
    return _UPLOAD_ID.fullmatch(upload_id) is not None


def upload_dir(upload_id: str) -> str:
    return f"{UPLOADS_ROOT}/{upload_id}"


def meta_path(upload_id: str) -> str:
    return f"{upload_dir(upload_id)}/meta.json"


def part_path(upload_id: str, index: int) -> str:
    return f"{upload_dir(upload_id)}/part-{index:05d}"


def part_index(name: str) -> int | None:
    """The index of a part file name (`part-00003` gives 3), None for any other name."""
    match = _PART_NAME.fullmatch(PurePosixPath(name).name)
    return int(match.group(1)) if match else None


def check_upload(filename: str, size: int) -> str:
    """Validate a new upload and return the bare file name. Raises ValueError."""
    name = PurePosixPath(filename.replace("\\", "/")).name.strip()
    if not name or name in {".", ".."}:
        raise ValueError("filename is required.")
    if size < 1:
        raise ValueError("size must be at least 1 byte.")
    if size > UPLOAD_MAX_BYTES:
        raise ValueError(f"size exceeds the upload limit of {UPLOAD_MAX_BYTES} bytes.")
    return name


def part_count(size: int, part_size: int = PART_SIZE) -> int:
    return -(-size // part_size)


def expected_part_size(size: int, index: int, part_size: int = PART_SIZE) -> int:
    """The exact byte length part `index` must have. Raises ValueError when out of range."""
    count = part_count(size, part_size)
    if index < 0 or index >= count:
        raise ValueError(f"part index must be between 0 and {count - 1}.")
    if index < count - 1:
        return part_size
    return size - part_size * (count - 1)


def missing_parts(listing: dict[int, int], size: int, part_size: int = PART_SIZE) -> list[int]:
    """Indexes of parts that are absent or stored with the wrong length, in order."""
    return [
        index
        for index in range(part_count(size, part_size))
        if listing.get(index) != expected_part_size(size, index, part_size)
    ]


def check_complete(listing: dict[int, int], size: int, part_size: int = PART_SIZE) -> None:
    """Raise ValueError unless every part is stored at its exact length and nothing else is."""
    if size < 1 or size > UPLOAD_MAX_BYTES:
        raise ValueError(f"upload size {size} is outside 1..{UPLOAD_MAX_BYTES} bytes.")
    missing = missing_parts(listing, size, part_size)
    if missing:
        shown = ", ".join(str(index) for index in missing[:10])
        more = f" and {len(missing) - 10} more" if len(missing) > 10 else ""
        raise ValueError(f"upload is incomplete: parts {shown}{more} are missing or short.")
    extra = sorted(index for index in listing if index >= part_count(size, part_size))
    if extra:
        raise ValueError(f"upload has parts past its size: {extra[:10]}.")
