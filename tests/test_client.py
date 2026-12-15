import io
import json
import sys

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
