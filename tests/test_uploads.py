"""CPU tests of the parts upload: size rules, the Volume helpers on a fake Volume."""

import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import modal
import pytest

from rtx_vsr import uploads, web_uploads
from rtx_vsr.uploads import (
    PART_SIZE,
    UPLOAD_MAX_BYTES,
    check_complete,
    check_upload,
    expected_part_size,
    missing_parts,
    part_count,
    part_index,
    part_path,
    valid_upload_id,
)

UPLOAD_ID = "0123456789abcdef0123456789abcdef"


def test_part_path_and_index_round_trip():
    assert part_path(UPLOAD_ID, 3) == f"/uploads/{UPLOAD_ID}/part-00003"
    assert part_index(part_path(UPLOAD_ID, 3)) == 3
    assert part_index(f"uploads/{UPLOAD_ID}/meta.json") is None
    assert part_index("part-3") is None


def test_part_sizes_exact_multiple_and_remainder():
    assert part_count(PART_SIZE) == 1
    assert part_count(PART_SIZE + 1) == 2
    assert expected_part_size(2 * PART_SIZE, 1) == PART_SIZE
    size = 2 * PART_SIZE + 5
    assert [expected_part_size(size, i) for i in range(part_count(size))] == [
        PART_SIZE,
        PART_SIZE,
        5,
    ]
    with pytest.raises(ValueError):
        expected_part_size(size, 3)
    with pytest.raises(ValueError):
        expected_part_size(size, -1)


def test_missing_parts_finds_a_gap_and_a_short_part():
    size = 3 * 10 + 4
    listing = {0: 10, 2: 9, 3: 4}
    assert missing_parts(listing, size, part_size=10) == [1, 2]


def test_check_complete_accepts_full_listing_with_short_last_part():
    check_complete({0: 10, 1: 10, 2: 4}, 24, part_size=10)


def test_check_complete_rejects_gap_short_last_part_and_extra_part():
    with pytest.raises(ValueError, match="parts 1 "):
        check_complete({0: 10, 2: 4}, 24, part_size=10)
    with pytest.raises(ValueError, match="parts 2 "):
        check_complete({0: 10, 1: 10, 2: 3}, 24, part_size=10)
    with pytest.raises(ValueError, match="past its size"):
        check_complete({0: 10, 1: 10, 2: 4, 3: 1}, 24, part_size=10)


def test_size_limit():
    assert check_upload("dir/Movie.mkv", UPLOAD_MAX_BYTES) == "Movie.mkv"
    with pytest.raises(ValueError, match="limit"):
        check_upload("Movie.mkv", UPLOAD_MAX_BYTES + 1)
    with pytest.raises(ValueError):
        check_upload("Movie.mkv", 0)
    with pytest.raises(ValueError):
        check_upload("", 10)
    with pytest.raises(ValueError):
        check_complete({}, UPLOAD_MAX_BYTES + 1)


def test_upload_id_shape():
    assert valid_upload_id(UPLOAD_ID)
    assert not valid_upload_id("../" + UPLOAD_ID[3:])
    assert not valid_upload_id(UPLOAD_ID.upper())


class _Aio:
    def __init__(self, fn):
        self.aio = fn


class FakeVolume:
    """The slice of the modal.Volume API the web tier uses, kept in a dict."""

    def __init__(self, files=None):
        self.files: dict[str, bytes] = dict(files or {})
        self.listdir = _Aio(self._listdir)
        self.read_file = _Aio(self._read_file)

        self.remove_file = _Aio(self._remove_file)

    async def _listdir(self, path):
        prefix = path.rstrip("/") + "/"
        found = [
            SimpleNamespace(path=name.lstrip("/"), size=len(data))
            for name, data in self.files.items()
            if name.startswith(prefix) or name == path
        ]
        if not found:  # the Volume API raises for a missing path
            raise modal.exception.NotFoundError(path)
        return found

    async def _read_file(self, path):
        if path not in self.files:
            raise FileNotFoundError(path)
        data = self.files[path]
        for start in range(0, len(data), 4):
            yield data[start : start + 4]

    async def _remove_file(self, path, recursive=False):
        prefix = path.rstrip("/") + "/"
        gone = [name for name in self.files if name == path or name.startswith(prefix)]
        if not gone:
            raise FileNotFoundError(path)
        for name in gone:
            del self.files[name]


def _stored_upload(data: bytes, part_size: int) -> FakeVolume:
    meta = {"filename": "Show.mkv", "size": len(data), "part_size": part_size}
    files = {uploads.meta_path(UPLOAD_ID): json.dumps(meta).encode()}
    for index in range(part_count(len(data), part_size)):
        chunk = data[index * part_size : (index + 1) * part_size]
        files[part_path(UPLOAD_ID, index)] = chunk
    return FakeVolume(files)


def test_read_upload_lists_parts_and_refuses_unknown_ids():
    volume = _stored_upload(b"abcdefghijk", part_size=4)
    meta, listing = asyncio.run(web_uploads.read_upload(volume, UPLOAD_ID))
    assert meta["filename"] == "Show.mkv"
    assert listing == {0: 4, 1: 4, 2: 3}
    with pytest.raises(FileNotFoundError):
        asyncio.run(web_uploads.read_upload(volume, "f" * 32))
    with pytest.raises(FileNotFoundError):
        asyncio.run(web_uploads.read_upload(volume, "../escape"))


@pytest.fixture
def mount(tmp_path, monkeypatch):
    monkeypatch.setattr(web_uploads, "JOBS_DIR", tmp_path)

    def prepare(volume):
        async def reload():
            for name, data in volume.files.items():
                path = tmp_path / name.lstrip("/")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)

        async def commit():
            volume.files = {
                "/" + str(path.relative_to(tmp_path)): path.read_bytes()
                for path in tmp_path.rglob("*") if path.is_file()
            }

        volume.reload = _Aio(reload)
        volume.commit = _Aio(commit)
        return volume

    return prepare


def test_assemble_joins_parts_in_order_and_drops_the_upload(mount):
    data = bytes(range(23))
    volume = mount(_stored_upload(data, part_size=5))
    size = asyncio.run(web_uploads.assemble_upload(volume, UPLOAD_ID, "/job1/input.mkv"))
    assert size == 23
    assert volume.files["/job1/input.mkv"] == data
    assert not [name for name in volume.files if name.startswith("/uploads/")]


def test_assemble_refuses_an_incomplete_upload_and_keeps_it(mount):
    volume = mount(_stored_upload(bytes(range(23)), part_size=5))
    del volume.files[part_path(UPLOAD_ID, 2)]
    with pytest.raises(ValueError, match="incomplete"):
        asyncio.run(web_uploads.assemble_upload(volume, UPLOAD_ID, "/job1/input.mkv"))
    assert "/job1/input.mkv" not in volume.files
    assert part_path(UPLOAD_ID, 0) in volume.files


def test_web_uploads_keeps_route_annotations_evaluated():
    """`put_part(request: Request)` needs a real class, not the string "Request".

    FastAPI is imported inside `add_upload_routes`, so postponed annotations would turn
    `request` into a required query field and every part PUT would answer 422 (bench
    2026-12-15). The CPU test venv has no FastAPI, so check the module flag instead.
    """
    from rtx_vsr import web_uploads

    assert not hasattr(web_uploads, "annotations")


class _GoneVolume:
    def __init__(self, exc):
        self.exc = exc

        class _Remove:
            async def aio(_self, path, recursive=False):
                raise self.exc

        self.remove_file = _Remove()


@pytest.mark.parametrize(
    "exc",
    [
        FileNotFoundError("/x"),
        modal.exception.NotFoundError("gone"),
        modal.exception.InvalidError("No such file or directory."),
    ],
)
def test_remove_if_present_treats_a_missing_path_as_done(exc):
    from rtx_vsr import web_uploads

    asyncio.run(web_uploads.remove_if_present(_GoneVolume(exc), "/x"))


def test_remove_if_present_raises_other_invalid_errors():
    from rtx_vsr import web_uploads

    with pytest.raises(modal.exception.InvalidError):
        asyncio.run(
            web_uploads.remove_if_present(_GoneVolume(modal.exception.InvalidError("bad path")), "/x")
        )


def test_assemble_after_a_preemption_reuses_the_joined_input(mount):
    """Modal reruns a preempted run_from_upload; the parts are gone but the input is there."""
    data = bytes(range(23))
    volume = mount(_stored_upload(data, part_size=5))
    asyncio.run(web_uploads.assemble_upload(volume, UPLOAD_ID, "/job1/input.mkv"))
    size = asyncio.run(web_uploads.assemble_upload(volume, UPLOAD_ID, "/job1/input.mkv"))
    assert size == 23
    assert volume.files["/job1/input.mkv"] == data


def _timeout_of(name: str) -> int:
    """The `timeout=` of one Modal function or class in modal_app.py; Modal keeps none to read back."""
    import modal_app

    tree = ast.parse(Path(modal_app.__file__).read_text())
    (node,) = [n for n in tree.body if getattr(n, "name", None) == name]
    (value,) = [
        keyword.value
        for decorator in node.decorator_list
        if isinstance(decorator, ast.Call)
        for keyword in decorator.keywords
        if keyword.arg == "timeout"
    ]
    return eval(compile(ast.Expression(value), name, "eval"), vars(modal_app))


def test_an_upload_job_outlasts_a_worker_that_waited_for_a_gpu():
    """Its clock runs while the worker is queued, and the worker's own clock does not."""
    queued = 3600
    assembling = 1800
    assert _timeout_of("run_from_upload") >= assembling + queued + _timeout_of("UpscaleWorker")


def test_assemble_without_parts_or_input_still_refuses(mount):
    with pytest.raises(FileNotFoundError):
        asyncio.run(web_uploads.assemble_upload(mount(FakeVolume()), UPLOAD_ID, "/job1/input.mkv"))


class FakeDict:
    """modal.Dict's get/put(skip_if_exists)/pop, kept in a dict."""

    def __init__(self):
        self.data: dict = {}
        self.get = _Aio(self._get)
        self.put = _Aio(self._put)
        self.pop = _Aio(self._pop)

    async def _get(self, key, default=None):
        return self.data.get(key, default)

    async def _put(self, key, value, skip_if_exists=False):
        if skip_if_exists and key in self.data:
            return False
        self.data[key] = value
        return True

    async def _pop(self, key, default=None):
        return self.data.pop(key, default)


def _spawner(log):
    async def spawn():
        log.append("spawn")
        return SimpleNamespace(object_id=f"fc-{len(log)}")

    return spawn


def test_submit_once_starts_one_job_and_replays_the_answer():
    submits, log = FakeDict(), []
    first = asyncio.run(web_uploads.submit_once(submits, UPLOAD_ID, "job1", _spawner(log)))
    again = asyncio.run(web_uploads.submit_once(submits, UPLOAD_ID, "job2", _spawner(log)))
    assert first == {"call_id": "fc-1", "job_id": "job1"}
    assert again == first
    assert log == ["spawn"]


def test_submit_once_frees_the_upload_when_the_spawn_fails():
    submits = FakeDict()

    async def broken():
        raise RuntimeError("spawn refused")

    with pytest.raises(RuntimeError):
        asyncio.run(web_uploads.submit_once(submits, UPLOAD_ID, "job1", broken))
    assert UPLOAD_ID not in submits.data
    log = []
    answer = asyncio.run(web_uploads.submit_once(submits, UPLOAD_ID, "job2", _spawner(log)))
    assert answer == {"call_id": "fc-1", "job_id": "job2"} and log == ["spawn"]


def test_submit_once_reports_a_reservation_still_spawning(monkeypatch):
    submits = FakeDict()
    submits.data[UPLOAD_ID] = {"job_id": "job1"}

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(web_uploads.asyncio, "sleep", no_wait)
    log = []
    assert asyncio.run(web_uploads.submit_once(submits, UPLOAD_ID, "job2", _spawner(log))) is None
    assert log == []


def test_assemble_restarts_partial_copy(mount):
    volume = mount(_stored_upload(b"abcdefghijk", part_size=4))
    volume.files["/job1/.joining"] = b"stale"
    asyncio.run(web_uploads.assemble_upload(volume, UPLOAD_ID, "/job1/input.mkv"))
    assert volume.files == {"/job1/input.mkv": b"abcdefghijk"}


def test_assemble_preempted_after_commit_finishes_cleanup(mount):
    volume = mount(_stored_upload(b"abcdefghijk", part_size=4))
    volume.files["/job1/input.mkv"] = b"abcdefghijk"
    del volume.files[part_path(UPLOAD_ID, 1)]
    asyncio.run(web_uploads.assemble_upload(volume, UPLOAD_ID, "/job1/input.mkv"))
    assert volume.files == {"/job1/input.mkv": b"abcdefghijk"}


@pytest.mark.parametrize("failure", [OSError, modal.exception.InputCancellation, KeyboardInterrupt])
def test_join_interruption_cleans_job_except_on_preemption(mount, tmp_path, monkeypatch, failure):
    import modal_app

    volume = mount(_stored_upload(b"abcdefghijk", part_size=4))
    monkeypatch.setattr(modal_app, "jobs_volume", volume)
    monkeypatch.setattr(modal_app, "JOBS_DIR", tmp_path)

    def interrupted_copy(stream, out, length):
        out.write(stream.read(2))
        raise failure("interrupted")

    monkeypatch.setattr(web_uploads.shutil, "copyfileobj", interrupted_copy)
    with pytest.raises(failure, match="interrupted"):
        asyncio.run(modal_app.run_from_upload.local(UPLOAD_ID, "job1", "test.mkv", {}))
    assert not (tmp_path / "job1/input.mkv").exists()
    assert (tmp_path / "job1/.joining").exists() == (failure is KeyboardInterrupt)
    assert part_path(UPLOAD_ID, 0) in volume.files


@pytest.mark.parametrize("user_cancel", [True, False])
def test_async_join_cancellation_preserves_only_preemption(mount, tmp_path, monkeypatch, user_cancel):
    import modal_app

    volume = mount(_stored_upload(b"abcdefghijk", part_size=4))
    monkeypatch.setattr(modal_app, "jobs_volume", volume)
    monkeypatch.setattr(modal_app, "JOBS_DIR", tmp_path)

    def cancel_during_copy(stream, out, length):
        out.write(stream.read())
        task = asyncio.current_task()
        assert task is not None
        if user_cancel:
            task.cancel("Input was cancelled by user")
        else:
            task.cancel()

    monkeypatch.setattr(web_uploads.shutil, "copyfileobj", cancel_during_copy)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(modal_app.run_from_upload.local(UPLOAD_ID, "job1", "test.mkv", {}))
    assert (tmp_path / "job1").exists() == (not user_cancel)
    assert part_path(UPLOAD_ID, 0) in volume.files
