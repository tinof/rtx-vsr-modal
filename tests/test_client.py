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
