"""CPU tests of the web tier's pure helpers: request validation and the failure mapping."""

import pytest

import modal_app
from rtx_vsr.hdr import HdrRequestError

PARAMS = {
    "resize_type": "target dimensions",
    "scale": 2.0,
    "width": 3840,
    "height": 2160,
    "quality": "HIGHBITRATE_ULTRA",
    "keep_aspect_ratio": True,
    "preprocess": None,
    "truehdr": "on",
    "master_display": "",
    "max_cll": "",
    "container": "mkv",
    "strength": 1.0,
    "preprocess_strength": 1.0,
    "frame_generation": "",
}


def test_validate_accepts_a_truehdr_mkv_video_request():
    modal_app._validate_upscale_request("Show.S01E01.mkv", None, PARAMS)


@pytest.mark.parametrize(
    ("change", "name", "message"),
    [
        ({"truehdr": "on"}, "still.png", "video inputs only"),
        ({"truehdr": "", "container": "mkv"}, "still.png", "video inputs only"),
        ({"width": 0}, "Show.mkv", "positive"),
        ({"width": 20000}, "Show.mkv", "maximum supported edge"),
        ({"strength": 1.5}, "Show.mkv", "between 0.0 and 1.0"),
        ({"truehdr": "", "container": "mp4", "frame_generation": "on"}, "still.png",
         "video inputs only"),
        ({"frame_generation": "ultra"}, "Show.mkv", "Unsupported frame_generation"),
    ],
)
def test_validate_rejects_bad_requests(change, name, message):
    with pytest.raises(ValueError, match=message):
        modal_app._validate_upscale_request(name, None, {**PARAMS, **change})


def test_failure_detail_maps_request_errors_to_400_and_the_rest_to_500():
    assert modal_app._failure_detail(HdrRequestError("HDR10 request: bad")) == (
        400,
        "HDR10 request: bad",
    )
    assert modal_app._failure_detail(RuntimeError("Upscaling only: 1x")) == (400, "Upscaling only: 1x")
    assert modal_app._failure_detail(
        RuntimeError("Frame generation request: video inputs only")
    )[0] == 400
    assert modal_app._failure_detail(RuntimeError("NVENC died")) == (
        500,
        "Upscaling failed: NVENC died",
    )
