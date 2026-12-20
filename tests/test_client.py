import io
import json
import sys
from pathlib import Path

import pytest
import requests

import modal_client


def _mock_response(
    status_code: int = 200,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
    json_data: dict | None = None,
) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status_code
    if headers:
        resp.headers.update(headers)
    if json_data is not None:
        resp._content = json.dumps(json_data).encode("utf-8")
        resp.headers.setdefault("content-type", "application/json")
    else:
        resp._content = body
    resp.raw = io.BytesIO(resp._content)
    return resp


def test_extract_filename():
    assert modal_client._extract_filename('attachment; filename="example.png"') == "example.png"
    assert modal_client._extract_filename("attachment; filename=example.mp4") == "example.mp4"
    assert modal_client._extract_filename("inline") is None
    assert modal_client._extract_filename(None) is None


def test_default_output_path(tmp_path):
    src = tmp_path / "show.mkv"
    resp_header = _mock_response(
        headers={"content-disposition": 'attachment; filename="show_upscaled.mkv"'}
    )
    assert modal_client._default_output_path(src, resp_header) == tmp_path / "show_upscaled.mkv"

    resp_mp4 = _mock_response(headers={"content-type": "video/mp4"})
    assert modal_client._default_output_path(src, resp_mp4) == tmp_path / "show_upscaled.mp4"

    resp_mkv = _mock_response(headers={"content-type": "video/x-matroska"})
    assert modal_client._default_output_path(src, resp_mkv) == tmp_path / "show_upscaled.mkv"

    resp_png = _mock_response(headers={"content-type": "image/png"})
    assert modal_client._default_output_path(tmp_path / "pic.png", resp_png) == (
        tmp_path / "pic_upscaled.png"
    )


def test_parse_args_requires_input_or_call_id(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["modal_client.py", "--endpoint", "https://example.test"])
    with pytest.raises(SystemExit) as exc:
        modal_client._parse_args()
    assert exc.value.code == 2


def test_parse_args_missing_input_file(monkeypatch, tmp_path):
    missing = tmp_path / "missing.mkv"
    monkeypatch.setattr(
        sys,
        "argv",
        ["modal_client.py", "--endpoint", "https://example.test", "--input", str(missing)],
    )
    with pytest.raises(FileNotFoundError):
        modal_client._parse_args()


def test_parse_args_defaults_and_flags(monkeypatch, tmp_path):
    video = tmp_path / "sample.mkv"
    video.write_bytes(b"video")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "modal_client.py",
            "--endpoint",
            "https://example.test",
            "--input",
            str(video),
            "--no-keep-aspect-ratio",
            "--truehdr",
        ],
    )
    args, input_path = modal_client._parse_args()
    assert input_path == video
    assert args.resize_type == "scale by multiplier"
    assert args.scale == 2.0
    assert args.quality == "HIGHBITRATE_ULTRA"
    assert args.container == "mp4"
    assert args.strength == 1.0
    assert args.preprocess_strength == 1.0
    assert args.frame_generation == ""
    assert args.keep_aspect_ratio is False
    assert args.truehdr == "on"


def test_run_submit_poll_download(monkeypatch, tmp_path):
    monkeypatch.setenv("MODAL_KEY", "key")
    monkeypatch.setenv("MODAL_SECRET", "secret")
    video = tmp_path / "sample.mkv"
    video.write_bytes(b"source-bytes")

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "modal_client.py",
            "--endpoint",
            "https://example.test/",
            "--input",
            str(video),
            "--poll-interval",
            "0",
        ],
    )

    posts: list[tuple[str, str]] = []

    def fake_post(url, data, files, headers, timeout):
        filename, fh, _ = files["file"]
        posts.append((url, filename))
        assert fh.read() == b"source-bytes"
        return _mock_response(200, json_data={"call_id": "fc-123"})

    polls = iter(
        [
            _mock_response(202),
            _mock_response(
                200,
                headers={
                    "content-disposition": 'attachment; filename="sample_upscaled.mp4"',
                    "content-length": "8",
                },
                body=b"upscaled",
            ),
        ]
    )

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(requests, "get", lambda *a, **kw: next(polls))
    monkeypatch.setattr(modal_client.time, "sleep", lambda _: None)

    modal_client.run()

    assert posts == [("https://example.test/upscale", "sample.mkv")]
    out = tmp_path / "sample_upscaled.mp4"
    assert out.read_bytes() == b"upscaled"
    assert not (tmp_path / "sample_upscaled.mp4.part").exists()


def test_run_resume_with_call_id(monkeypatch, tmp_path):
    monkeypatch.setenv("MODAL_KEY", "key")
    monkeypatch.setenv("MODAL_SECRET", "secret")
    out_path = tmp_path / "nested" / "custom.mp4"

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "modal_client.py",
            "--endpoint",
            "https://example.test",
            "--call-id",
            "fc-999",
            "--output",
            str(out_path),
        ],
    )

    def fail_post(*args, **kwargs):
        raise AssertionError("POST /upscale must not be called when --call-id is set")

    monkeypatch.setattr(requests, "post", fail_post)
    monkeypatch.setattr(
        requests,
        "get",
        lambda *a, **kw: _mock_response(
            200,
            headers={"content-length": "4"},
            body=b"done",
        ),
    )

    modal_client.run()
    assert out_path.read_bytes() == b"done"


def test_download_truncated_keeps_part(tmp_path):
    src = tmp_path / "sample.mp4"
    resp = _mock_response(
        200,
        headers={
            "content-disposition": 'attachment; filename="sample_upscaled.mp4"',
            "content-length": "100",
        },
        body=b"short",
    )
    args = modal_client._build_parser().parse_args(
        ["--endpoint", "https://example.test", "--call-id", "fc-1"]
    )
    with pytest.raises(SystemExit):
        modal_client._download(args, src, resp)
    assert (tmp_path / "sample_upscaled.mp4.part").read_bytes() == b"short"
    assert not (tmp_path / "sample_upscaled.mp4").exists()


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ("0+20", ("0", "20")),
        ("300+20", ("300", "20")),
        ("12.5+7.25", ("12.5", "7.25")),
        ("01:30+15.5", ("01:30", "15.5")),
        ("00:05:00+20", ("00:05:00", "20")),
        ("00:05:00.250+00:00:20.5", ("00:05:00.250", "00:00:20.5")),
    ],
)
def test_parse_clip_spec_valid(spec, expected):
    assert modal_client._parse_clip_spec(spec) == expected


@pytest.mark.parametrize(
    "spec",
    [
        "",
        "+",
        "+20",
        "10+",
        "20",
        "10+20+5",
        "10+0",
        "10+0.0",
        "10+00:00",
        "10+00:00:00",
        "10+00:00:00.000",
        "-5+20",
        "10+-5",
        "abc+20",
        "10+20s",
        "00:60:00+20",
        "00:00:60+20",
        "01:60+20",
        "1:2:3:4+20",
        " 10+20",
        "10 +20",
        "²+20",
    ],
)
def test_parse_clip_spec_invalid(spec):
    with pytest.raises(ValueError):
        modal_client._parse_clip_spec(spec)


def test_parse_args_rejects_clip_with_call_id(monkeypatch, tmp_path):
    video = tmp_path / "sample.mkv"
    video.write_bytes(b"v")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "modal_client.py",
            "--endpoint",
            "https://example.test",
            "--input",
            str(video),
            "--call-id",
            "fc-123",
            "--clip",
            "0+20",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        modal_client._parse_args()
    assert exc.value.code == 2


@pytest.mark.parametrize("filename", ["still.png", "photo.jpg", "cover.webp", "scan.tif"])
def test_parse_args_rejects_clip_for_image_inputs(monkeypatch, tmp_path, filename):
    image = tmp_path / filename
    image.write_bytes(b"img")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "modal_client.py",
            "--endpoint",
            "https://example.test",
            "--input",
            str(image),
            "--clip",
            "0+20",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        modal_client._parse_args()
    assert exc.value.code == 2


def test_parse_args_rejects_empty_and_invalid_clip(monkeypatch, tmp_path):
    video = tmp_path / "sample.mkv"
    video.write_bytes(b"v")
    for bad in ("", "10+0", "bad"):
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "modal_client.py",
                "--endpoint",
                "https://example.test",
                "--input",
                str(video),
                "--clip",
                bad,
            ],
        )
        with pytest.raises(SystemExit) as exc:
            modal_client._parse_args()
        assert exc.value.code == 2


def test_extract_clip_ffmpeg_argv(monkeypatch, tmp_path):
    src = tmp_path / "episode 01.mkv"
    src.write_bytes(b"v")
    out_dir = tmp_path / "temp_slice"
    out_dir.mkdir()
    captured: list[list[str]] = []

    def fake_run(cmd, capture_output, text, check):
        captured.append(cmd)
        assert capture_output is True
        assert text is True
        assert check is False
        return modal_client.subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(modal_client.subprocess, "run", fake_run)
    clip_path = modal_client._extract_clip(src, "00:05:00+20", out_dir)

    expected_clip = out_dir / "episode 01_clip.mkv"
    assert clip_path == expected_clip
    assert captured == [
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            "00:05:00",
            "-i",
            str(src),
            "-t",
            "20",
            "-map",
            "0:v",
            "-map",
            "0:a?",
            "-map",
            "0:s?",
            "-c",
            "copy",
            "-abort_on",
            "empty_output",
            str(expected_clip),
        ]
    ]


def test_extract_clip_missing_ffmpeg(monkeypatch, tmp_path):
    src = tmp_path / "episode.mkv"
    src.write_bytes(b"v")

    def missing_run(*args, **kwargs):
        raise FileNotFoundError("No such file or directory: 'ffmpeg'")

    monkeypatch.setattr(modal_client.subprocess, "run", missing_run)
    with pytest.raises(SystemExit) as exc:
        modal_client._extract_clip(src, "0+20", tmp_path)
    assert "ffmpeg" in str(exc.value).lower()


def test_extract_clip_nonzero_exit_includes_stderr(monkeypatch, tmp_path):
    src = tmp_path / "episode.mkv"
    src.write_bytes(b"v")

    def fail_run(cmd, **kwargs):
        return modal_client.subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr="Invalid data found when processing input\n"
        )

    monkeypatch.setattr(modal_client.subprocess, "run", fail_run)
    with pytest.raises(SystemExit) as exc:
        modal_client._extract_clip(src, "0+20", tmp_path)
    assert "Invalid data found when processing input" in str(exc.value)


def test_extract_clip_aborts_on_empty_output(monkeypatch, tmp_path):
    src = tmp_path / "episode.mkv"
    src.write_bytes(b"v")

    def empty_output_run(cmd, **kwargs):
        has_abort = any(
            cmd[i : i + 2] == ["-abort_on", "empty_output"] for i in range(len(cmd) - 1)
        )
        if has_abort:
            return modal_client.subprocess.CompletedProcess(
                cmd,
                234,
                stdout="",
                stderr="[out#0/matroska] Output file is empty, nothing was encoded\n",
            )
        Path(cmd[-1]).write_bytes(b"header-only")
        return modal_client.subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(modal_client.subprocess, "run", empty_output_run)
    with pytest.raises(SystemExit) as exc:
        modal_client._extract_clip(src, "99999+20", tmp_path)
    assert "empty" in str(exc.value).lower()


def test_run_clip_saves_next_to_original_and_cleans_temp_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("MODAL_KEY", "key")
    monkeypatch.setenv("MODAL_SECRET", "secret")
    source_dir = tmp_path / "season1"
    source_dir.mkdir()
    video = source_dir / "ep01.mkv"
    video.write_bytes(b"full-episode")

    created_temp_dirs: list[Path] = []
    real_tempdir = modal_client.tempfile.TemporaryDirectory

    def tracking_tempdir(*args, **kwargs):
        ctx = real_tempdir(*args, **kwargs)
        created_temp_dirs.append(Path(ctx.name))
        return ctx

    monkeypatch.setattr(modal_client.tempfile, "TemporaryDirectory", tracking_tempdir)

    def fake_ffmpeg(cmd, **kwargs):
        clip_target = Path(cmd[-1])
        clip_target.write_bytes(b"clip-bytes")
        return modal_client.subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(modal_client.subprocess, "run", fake_ffmpeg)

    uploaded_names: list[str] = []

    def fake_post(url, data, files, headers, timeout):
        filename, fh, _ = files["file"]
        uploaded_names.append(filename)
        assert fh.read() == b"clip-bytes"
        return _mock_response(200, json_data={"call_id": "fc-clip"})

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(
        requests,
        "get",
        lambda *a, **kw: _mock_response(
            200,
            headers={
                "content-disposition": 'attachment; filename="ep01_clip_upscaled.mp4"',
                "content-length": "12",
            },
            body=b"upscaledclip",
        ),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "modal_client.py",
            "--endpoint",
            "https://example.test",
            "--input",
            str(video),
            "--clip",
            "00:05:00+20",
        ],
    )

    modal_client.run()

    assert uploaded_names == ["ep01_clip.mkv"]
    assert len(created_temp_dirs) == 1
    assert not created_temp_dirs[0].exists()
    expected_out = source_dir / "ep01_clip_upscaled.mp4"
    assert expected_out.read_bytes() == b"upscaledclip"
    assert not (created_temp_dirs[0] / "ep01_clip_upscaled.mp4").exists()


def test_run_clip_cleans_temp_dir_on_ffmpeg_failure(monkeypatch, tmp_path):
    monkeypatch.setenv("MODAL_KEY", "key")
    monkeypatch.setenv("MODAL_SECRET", "secret")
    video = tmp_path / "ep01.mkv"
    video.write_bytes(b"full-episode")

    created_temp_dirs: list[Path] = []
    real_tempdir = modal_client.tempfile.TemporaryDirectory

    def tracking_tempdir(*args, **kwargs):
        ctx = real_tempdir(*args, **kwargs)
        created_temp_dirs.append(Path(ctx.name))
        return ctx

    monkeypatch.setattr(modal_client.tempfile, "TemporaryDirectory", tracking_tempdir)

    def fail_ffmpeg(cmd, **kwargs):
        return modal_client.subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom")

    monkeypatch.setattr(modal_client.subprocess, "run", fail_ffmpeg)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "modal_client.py",
            "--endpoint",
            "https://example.test",
            "--input",
            str(video),
            "--clip",
            "0+20",
        ],
    )

    with pytest.raises(SystemExit) as exc:
        modal_client.run()
    assert "boom" in str(exc.value)
    assert len(created_temp_dirs) == 1
    assert not created_temp_dirs[0].exists()


def test_parse_batch_args_expands_directory_sorted_and_skips_generated(monkeypatch, tmp_path):
    media_dir = tmp_path / "season1"
    media_dir.mkdir()
    for name in (
        "b.mkv",
        "a.mp4",
        "cover.png",
        "a_upscaled.mp4",
        "b.mkv.part",
        "notes.txt",
        "sub.srt",
    ):
        (media_dir / name).write_bytes(b"data")
    nested = media_dir / "nested"
    nested.mkdir()
    (nested / "ignored.mkv").write_bytes(b"nested")

    monkeypatch.setattr(
        sys,
        "argv",
        ["modal_client.py", "--endpoint", "https://example.test", "--input", str(media_dir)],
    )
    args, input_paths, output_is_dir = modal_client._parse_batch_args()

    assert args.max_parallel == 2
    assert output_is_dir is True
    assert input_paths == [media_dir / "a.mp4", media_dir / "b.mkv", media_dir / "cover.png"]


def test_parse_batch_args_rejects_empty_or_non_media_directory(monkeypatch, tmp_path):
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    ignored_dir = tmp_path / "ignored_only"
    ignored_dir.mkdir()
    (ignored_dir / "notes.txt").write_text("hi")
    (ignored_dir / "ep01_upscaled.mp4").write_bytes(b"done")
    (ignored_dir / "ep01.mp4.part").write_bytes(b"partial")

    for target in (empty_dir, ignored_dir):
        monkeypatch.setattr(
            sys,
            "argv",
            ["modal_client.py", "--endpoint", "https://example.test", "--input", str(target)],
        )
        with pytest.raises(SystemExit) as exc:
            modal_client._parse_batch_args()
        assert exc.value.code == 2


def test_parse_batch_args_missing_explicit_input_path(monkeypatch, tmp_path):
    present = tmp_path / "ep01.mkv"
    present.write_bytes(b"v")
    missing = tmp_path / "ep02.mkv"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "modal_client.py",
            "--endpoint",
            "https://example.test",
            "--input",
            str(present),
            str(missing),
        ],
    )
    with pytest.raises(FileNotFoundError):
        modal_client._parse_batch_args()


@pytest.mark.parametrize("bad_value", ["0", "-1"])
def test_parse_batch_args_rejects_invalid_max_parallel(monkeypatch, tmp_path, bad_value):
    video = tmp_path / "ep01.mkv"
    video.write_bytes(b"v")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "modal_client.py",
            "--endpoint",
            "https://example.test",
            "--input",
            str(video),
            "--max-parallel",
            bad_value,
        ],
    )
    with pytest.raises(SystemExit) as exc:
        modal_client._parse_batch_args()
    assert exc.value.code == 2


def test_parse_batch_args_rejects_call_id_with_multiple_or_dir_inputs(monkeypatch, tmp_path):
    media_dir = tmp_path / "season1"
    media_dir.mkdir()
    ep1 = media_dir / "ep01.mkv"
    ep2 = media_dir / "ep02.mkv"
    ep1.write_bytes(b"1")
    ep2.write_bytes(b"2")

    for inputs in ([str(ep1), str(ep2)], [str(media_dir)]):
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "modal_client.py",
                "--endpoint",
                "https://example.test",
                "--call-id",
                "fc-123",
                "--input",
                *inputs,
            ],
        )
        with pytest.raises(SystemExit) as exc:
            modal_client._parse_batch_args()
        assert exc.value.code == 2


def test_parse_batch_args_rejects_output_file_for_batch_or_directory(monkeypatch, tmp_path):
    media_dir = tmp_path / "season1"
    media_dir.mkdir()
    ep1 = media_dir / "ep01.mkv"
    ep1.write_bytes(b"1")
    ep2 = tmp_path / "ep02.mkv"
    ep2.write_bytes(b"2")
    existing_file = tmp_path / "already_a_file.mp4"
    existing_file.write_bytes(b"x")

    for inputs in ([str(ep1), str(ep2)], [str(media_dir)]):
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "modal_client.py",
                "--endpoint",
                "https://example.test",
                "--input",
                *inputs,
                "--output",
                str(existing_file),
            ],
        )
        with pytest.raises(SystemExit) as exc:
            modal_client._parse_batch_args()
        assert exc.value.code == 2


def test_parse_batch_args_rejects_clip_with_image_in_directory(monkeypatch, tmp_path):
    media_dir = tmp_path / "mixed"
    media_dir.mkdir()
    (media_dir / "ep01.mkv").write_bytes(b"video")
    (media_dir / "cover.png").write_bytes(b"image")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "modal_client.py",
            "--endpoint",
            "https://example.test",
            "--input",
            str(media_dir),
            "--clip",
            "0+10",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        modal_client._parse_batch_args()
    assert exc.value.code == 2


def test_run_batch_parallel_submit_poll_503_retry_and_output_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("MODAL_KEY", "key")
    monkeypatch.setenv("MODAL_SECRET", "secret")
    src_dir = tmp_path / "season1"
    src_dir.mkdir()
    (src_dir / "ep01.mkv").write_bytes(b"src-1")
    (src_dir / "ep02.mkv").write_bytes(b"src-2")
    (src_dir / "ep01_upscaled.mp4").write_bytes(b"old-output")
    out_dir = tmp_path / "out_4k"

    submitted: list[str] = []
    lock = modal_client.threading.Lock()
    poll_counts = {"fc-ep01": 0, "fc-ep02": 0}
    max_workers_seen: list[int | None] = []
    real_executor = modal_client.concurrent.futures.ThreadPoolExecutor

    def tracking_executor(*args, **kwargs):
        max_workers_seen.append(kwargs.get("max_workers"))
        return real_executor(*args, **kwargs)

    def fake_post(url, data, files, headers, timeout):
        filename, fh, _ = files["file"]
        assert fh.read().startswith(b"src-")
        with lock:
            submitted.append(filename)
        call_id = f"fc-{Path(filename).stem}"
        return _mock_response(200, json_data={"call_id": call_id})

    def fake_get(url, headers, timeout, stream):
        call_id = url.rsplit("/", 1)[-1]
        with lock:
            poll_counts[call_id] += 1
            count = poll_counts[call_id]
        if call_id == "fc-ep01":
            if count == 1:
                return _mock_response(202)
            if count == 2:
                return _mock_response(503)
            return _mock_response(
                200,
                headers={"content-disposition": 'attachment; filename="ep01_custom.mkv"', "content-length": "5"},
                body=b"out-1",
            )
        return _mock_response(
            200,
            headers={"content-type": "video/x-matroska", "content-length": "5"},
            body=b"out-2",
        )

    monkeypatch.setattr(modal_client.concurrent.futures, "ThreadPoolExecutor", tracking_executor)
    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr(modal_client.time, "sleep", lambda _: None)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "modal_client.py",
            "--endpoint",
            "https://example.test",
            "--input",
            str(src_dir),
            "--output",
            str(out_dir),
            "--max-parallel",
            "2",
            "--poll-interval",
            "0",
        ],
    )

    modal_client.run()

    assert max_workers_seen == [2]
    assert sorted(submitted) == ["ep01.mkv", "ep02.mkv"]
    assert poll_counts["fc-ep01"] == 3
    assert (out_dir / "ep01_custom.mkv").read_bytes() == b"out-1"
    assert (out_dir / "ep02_upscaled.mkv").read_bytes() == b"out-2"


def test_run_batch_downloads_as_each_job_finishes(monkeypatch, tmp_path):
    monkeypatch.setenv("MODAL_KEY", "key")
    monkeypatch.setenv("MODAL_SECRET", "secret")
    slow = tmp_path / "slow.mkv"
    fast = tmp_path / "fast.mkv"
    slow.write_bytes(b"slow-src")
    fast.write_bytes(b"fast-src")

    events: list[str] = []
    events_lock = modal_client.threading.Lock()
    fast_downloaded = modal_client.threading.Event()
    fast_out = tmp_path / "fast_upscaled.mp4"

    def fake_post(url, data, files, headers, timeout):
        filename, _, _ = files["file"]
        return _mock_response(200, json_data={"call_id": f"fc-{Path(filename).stem}"})

    def fake_get(url, headers, timeout, stream):
        call_id = url.rsplit("/", 1)[-1]
        if call_id == "fc-fast":
            return _mock_response(200, headers={"content-type": "video/mp4", "content-length": "8"}, body=b"fast-out")
        if not fast_downloaded.is_set():
            fast_downloaded.wait(timeout=0.01)
            if not fast_downloaded.is_set():
                return _mock_response(202)
        with events_lock:
            events.append("poll200:slow")
        return _mock_response(200, headers={"content-type": "video/mp4", "content-length": "8"}, body=b"slow-out")

    real_download = modal_client._download_or_raise

    def wrapped_download(args, input_path, response, output_dir=None, label="", **kwargs):
        out = real_download(args, input_path, response, output_dir=output_dir, label=label, **kwargs)
        with events_lock:
            events.append(f"download:{input_path.stem}")
        if input_path.stem == "fast":
            fast_downloaded.set()
        return out

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr(modal_client, "_download_or_raise", wrapped_download)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "modal_client.py",
            "--endpoint",
            "https://example.test",
            "--input",
            str(slow),
            str(fast),
            "--max-parallel",
            "2",
            "--poll-interval",
            "0",
            "--timeout",
            "5",
        ],
    )

    modal_client.run()

    assert fast_out.read_bytes() == b"fast-out"
    assert (tmp_path / "slow_upscaled.mp4").read_bytes() == b"slow-out"
    assert events.index("download:fast") < events.index("poll200:slow")


def test_run_batch_partial_failure_reports_and_exits_nonzero(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("MODAL_KEY", "key")
    monkeypatch.setenv("MODAL_SECRET", "secret")
    ep1 = tmp_path / "ep01.mkv"
    ep2 = tmp_path / "ep02.mkv"
    ep3 = tmp_path / "ep03.mkv"
    for p in (ep1, ep2, ep3):
        p.write_bytes(b"src")

    def fake_post(url, data, files, headers, timeout):
        filename, _, _ = files["file"]
        return _mock_response(200, json_data={"call_id": f"fc-{Path(filename).stem}"})

    def fake_get(url, headers, timeout, stream):
        call_id = url.rsplit("/", 1)[-1]
        if call_id == "fc-ep02":
            return _mock_response(500, json_data={"detail": "gpu boom"})
        return _mock_response(200, headers={"content-type": "video/mp4", "content-length": "4"}, body=b"good")

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "modal_client.py",
            "--endpoint",
            "https://example.test",
            "--input",
            str(ep1),
            str(ep2),
            str(ep3),
            "--max-parallel",
            "2",
            "--poll-interval",
            "0",
        ],
    )

    with pytest.raises(SystemExit) as exc:
        modal_client.run()

    assert "1 of 3 batch job(s) failed" in str(exc.value)
    assert (tmp_path / "ep01_upscaled.mp4").read_bytes() == b"good"
    assert not (tmp_path / "ep02_upscaled.mp4").exists()
    assert (tmp_path / "ep03_upscaled.mp4").read_bytes() == b"good"
    out = capsys.readouterr().out
    assert "2/3 succeeded, 1 failed" in out
    assert "OK: ep01.mkv" in out
    assert "FAILED: ep02.mkv" in out
    assert "gpu boom" in out
    assert "OK: ep03.mkv" in out


def test_run_batch_clip_uses_separate_temp_dirs(monkeypatch, tmp_path):
    monkeypatch.setenv("MODAL_KEY", "key")
    monkeypatch.setenv("MODAL_SECRET", "secret")
    ep1 = tmp_path / "ep01.mkv"
    ep2 = tmp_path / "ep02.mkv"
    ep1.write_bytes(b"full-1")
    ep2.write_bytes(b"full-2")
    out_dir = tmp_path / "clips_out"

    created_temp_dirs: list[Path] = []
    lock = modal_client.threading.Lock()
    real_tempdir = modal_client.tempfile.TemporaryDirectory

    def tracking_tempdir(*args, **kwargs):
        ctx = real_tempdir(*args, **kwargs)
        with lock:
            created_temp_dirs.append(Path(ctx.name))
        return ctx

    def fake_ffmpeg(cmd, **kwargs):
        Path(cmd[-1]).write_bytes(b"clip-bytes")
        return modal_client.subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    uploaded: list[str] = []

    def fake_post(url, data, files, headers, timeout):
        filename, fh, _ = files["file"]
        assert fh.read() == b"clip-bytes"
        with lock:
            uploaded.append(filename)
        return _mock_response(200, json_data={"call_id": f"fc-{Path(filename).stem}"})

    def fake_get(url, headers, timeout, stream):
        stem = url.rsplit("/", 1)[-1].removeprefix("fc-")
        return _mock_response(
            200,
            headers={"content-disposition": f'attachment; filename="{stem}_upscaled.mp4"', "content-length": "4"},
            body=b"clip",
        )

    monkeypatch.setattr(modal_client.tempfile, "TemporaryDirectory", tracking_tempdir)
    monkeypatch.setattr(modal_client.subprocess, "run", fake_ffmpeg)
    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "modal_client.py",
            "--endpoint",
            "https://example.test",
            "--input",
            str(ep1),
            str(ep2),
            "--clip",
            "0+10",
            "--output",
            str(out_dir),
            "--max-parallel",
            "2",
            "--poll-interval",
            "0",
        ],
    )

    modal_client.run()

    assert sorted(uploaded) == ["ep01_clip.mkv", "ep02_clip.mkv"]
    assert len(created_temp_dirs) == 2
    assert created_temp_dirs[0] != created_temp_dirs[1]
    assert all(not d.exists() for d in created_temp_dirs)
    assert (out_dir / "ep01_clip_upscaled.mp4").read_bytes() == b"clip"
    assert (out_dir / "ep02_clip_upscaled.mp4").read_bytes() == b"clip"


def test_run_single_file_dir_uses_output_as_directory(monkeypatch, tmp_path):
    monkeypatch.setenv("MODAL_KEY", "key")
    monkeypatch.setenv("MODAL_SECRET", "secret")
    src_dir = tmp_path / "one_ep"
    src_dir.mkdir()
    (src_dir / "ep01.mkv").write_bytes(b"src")
    out_dir = tmp_path / "out_dir"

    monkeypatch.setattr(requests, "post", lambda *a, **kw: _mock_response(200, json_data={"call_id": "fc-1"}))
    monkeypatch.setattr(requests, "get", lambda *a, **kw: _mock_response(200, headers={"content-type": "video/mp4", "content-length": "4"}, body=b"done"))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "modal_client.py",
            "--endpoint",
            "https://example.test",
            "--input",
            str(src_dir),
            "--output",
            str(out_dir),
            "--poll-interval",
            "0",
        ],
    )

    modal_client.run()
    assert (out_dir / "ep01_upscaled.mp4").read_bytes() == b"done"


def test_run_batch_protects_source_files_from_output_overwrite(monkeypatch, tmp_path):
    monkeypatch.setenv("MODAL_KEY", "key")
    monkeypatch.setenv("MODAL_SECRET", "secret")
    src1 = tmp_path / "a.mp4"
    src2 = tmp_path / "a_upscaled.mp4"
    src1.write_bytes(b"source-a")
    src2.write_bytes(b"source-a-upscaled")

    uploaded: list[tuple[str, bytes]] = []

    def fake_post(url, data, files, headers, timeout):
        filename, fh, _ = files["file"]
        uploaded.append((filename, fh.read()))
        return _mock_response(200, json_data={"call_id": f"fc-{len(uploaded)}"})

    def fake_get(url, headers, timeout, stream):
        idx = url.rsplit("-", 1)[-1]
        body = f"out-{idx}".encode()
        return _mock_response(
            200,
            headers={"content-type": "video/mp4", "content-length": str(len(body))},
            body=body,
        )

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "modal_client.py",
            "--endpoint",
            "https://example.test",
            "--input",
            str(src1),
            str(src2),
            "--max-parallel",
            "1",
            "--poll-interval",
            "0",
        ],
    )

    modal_client.run()

    assert src1.read_bytes() == b"source-a"
    assert src2.read_bytes() == b"source-a-upscaled"
    assert uploaded == [("a.mp4", b"source-a"), ("a_upscaled.mp4", b"source-a-upscaled")]
    assert (tmp_path / "a_upscaled_upscaled.mp4").read_bytes() == b"out-2"
    alt_outputs = [
        p
        for p in tmp_path.glob("a_upscaled*.mp4")
        if p not in {src2, tmp_path / "a_upscaled_upscaled.mp4"}
    ]
    assert len(alt_outputs) == 1
    assert alt_outputs[0].read_bytes() == b"out-1"


def test_run_batch_allocates_distinct_output_paths_on_collision(monkeypatch, tmp_path):
    monkeypatch.setenv("MODAL_KEY", "key")
    monkeypatch.setenv("MODAL_SECRET", "secret")
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    ep_a = dir_a / "ep01.mkv"
    ep_b = dir_b / "ep01.mkv"
    ep_a.write_bytes(b"src-a")
    ep_b.write_bytes(b"src-b")
    out_dir = tmp_path / "out"

    seen_part_names: list[str] = []
    part_lock = modal_client.threading.Lock()
    real_open = Path.open

    def tracking_open(self, mode="r", *args, **kwargs):
        if self.name.endswith(".part") and "w" in mode:
            with part_lock:
                seen_part_names.append(self.name)
        return real_open(self, mode, *args, **kwargs)

    def fake_post(url, data, files, headers, timeout):
        _, fh, _ = files["file"]
        tag = fh.read().decode()
        return _mock_response(200, json_data={"call_id": f"fc-{tag}"})

    def fake_get(url, headers, timeout, stream):
        tag = url.rsplit("/", 1)[-1].removeprefix("fc-")
        body = f"upscaled-{tag}".encode()
        return _mock_response(
            200,
            headers={
                "content-disposition": 'attachment; filename="ep01_upscaled.mkv"',
                "content-length": str(len(body)),
            },
            body=body,
        )

    monkeypatch.setattr(Path, "open", tracking_open)
    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "modal_client.py",
            "--endpoint",
            "https://example.test",
            "--input",
            str(ep_a),
            str(ep_b),
            "--output",
            str(out_dir),
            "--max-parallel",
            "1",
            "--poll-interval",
            "0",
        ],
    )

    modal_client.run()

    assert (out_dir / "ep01_upscaled.mkv").read_bytes() == b"upscaled-src-a"
    assert (out_dir / "ep01_upscaled_2.mkv").read_bytes() == b"upscaled-src-b"
    assert len(seen_part_names) == 2
    assert len(set(seen_part_names)) == 2
