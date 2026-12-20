"""Request checks shared by the web tier and the worker: no GPU, no Modal objects."""

from rtx_vsr.config import (
    MAX_OUTPUT_EDGE,
    SAME_RES_QUALITIES,
    UPSCALE_QUALITIES,
    FrameGenerationRequestError,
    OutputDimensionExceededError,
    UpscaleOnlyError,
    UpscaleType,
    _is_video,
    _normalize_container,
    _normalize_frame_generation,
    _normalize_quality,
    _normalize_resize_type,
    _normalize_strength,
)
from rtx_vsr.containers import ContainerRequestError
from rtx_vsr.hdr import HdrRequestError, parse_hdr_settings


def _validate_upscale_request(input_name: str, mime_type: str | None, params: dict) -> None:
    """Raise ValueError for a request the worker would refuse, before any GPU time is spent."""
    if _normalize_quality(params["quality"]) not in UPSCALE_QUALITIES:
        raise ValueError(
            f"quality must be an upscaling mode {sorted(UPSCALE_QUALITIES)}; "
            f"same-resolution modes belong in `preprocess`."
        )
    preprocess = params["preprocess"]
    if preprocess and _normalize_quality(preprocess) not in SAME_RES_QUALITIES:
        raise ValueError(
            f"preprocess must be a same-resolution mode {sorted(SAME_RES_QUALITIES)}."
        )
    width, height = params["width"], params["height"]
    if _normalize_resize_type(params["resize_type"]) == UpscaleType.SCALE_BY:
        if params["scale"] < 1.0:
            raise ValueError("Scale must be >= 1.0 when resize_type is scale by multiplier.")
    else:
        if width < 1 or height < 1:
            raise ValueError("Output dimensions must be positive.")
        if width > MAX_OUTPUT_EDGE or height > MAX_OUTPUT_EDGE:
            raise ValueError(
                f"Output dimension exceeds maximum supported edge of {MAX_OUTPUT_EDGE} (got {width}x{height})."
            )
    is_video = _is_video(input_name, mime_type)
    hdr = parse_hdr_settings(params["truehdr"], params["master_display"], params["max_cll"])
    if hdr is not None and not is_video:
        raise ValueError("truehdr (HDR10 output) is for video inputs only.")
    if _normalize_container(params["container"]) != "mp4" and not is_video:
        raise ValueError("container applies to video inputs only.")
    _normalize_strength(params["strength"])
    _normalize_strength(params["preprocess_strength"], "preprocess_strength")
    if _normalize_frame_generation(params["frame_generation"]) and not is_video:
        raise ValueError("frame_generation applies to video inputs only.")


def _failure_detail(exc: BaseException) -> tuple[int, str]:
    """The HTTP status and detail for a failed job: 400 for a bad request, 500 otherwise."""
    msg = str(exc)
    if (
        isinstance(exc, (UpscaleOnlyError, OutputDimensionExceededError, HdrRequestError,
                         ContainerRequestError, FrameGenerationRequestError))
        or "HDR10 request:" in msg
        or "Frame generation request:" in msg
        or "Unsupported frame_generation" in msg
        or "Container request:" in msg
        or "Unsupported container" in msg
        or "must be between 0.0 and 1.0" in msg
        or "Upscaling only" in msg
        or "Output dimension exceeds" in msg
        or "Unsupported resize type" in msg
        or "Output dimensions must be positive" in msg
        or "Scale must be >= 1.0" in msg
    ):
        return 400, msg
    return 500, f"Upscaling failed: {exc}"
