import os
from enum import Enum
from pathlib import Path


# RTX PRO 6000 (Blackwell) is the only Modal GPU with 9th-gen NVENC; the
# data-center Blackwell parts (B200/B300) have no NVENC engine at all.
GPU_TYPE = os.getenv("MODAL_GPU", "RTX-PRO-6000")
# Both knobs exist so a benchmark variant can sweep them without editing this file.
# See CLAUDE.md section 6 for the measurements behind the defaults.
WORKER_CONCURRENCY = int(os.getenv("MODAL_WORKER_CONCURRENCY", "1"))
WORKER_CPU = float(os.getenv("MODAL_WORKER_CPU", "6"))
# Benchmarks only: pinning the pool to one container is the only way to measure input
# concurrency, since the autoscaler otherwise scales out rather than packing a container.
WORKER_MAX_CONTAINERS = int(os.getenv("MODAL_WORKER_MAX_CONTAINERS", "0")) or None
# Encoder quality point, chosen by measurement (2026-10-03, see docs/PERF-HISTORY.md):
# 1080p->4K BBC Blu-ray, same VSR frames, scored with VMAF 4K against a lossless encode.
# The encoder is the pipeline's binding stage (VSR alone is 3.5 ms/frame). One NVENC
# session, 4K encode only: P4+qres+UHQ 65 fps, P5+fullres+UHQ 38.5, P6 27.5, P7 ~24;
# end to end at these defaults ~36 fps.
#   * UHQ beats HQ: +1.7 VMAF at 19% fewer bits (P5, CQ 24). UHQ also turns on NVENC's
#     temporal filter and deeper lookahead, which PyNvVideoCodec cannot set separately.
#   * P5+fullres beats P4+qres by ~1.1 VMAF at equal bitrate.
#   * P6/P7 add 0.06-0.15 VMAF over P5 for ~30% more encode time: not worth it.
# Both encode paths read these, so the piped fallback stays directly comparable.
NVENC_PRESET = os.getenv("MODAL_NVENC_PRESET", "p5")
# fullres = two-pass at full resolution, qres = two-pass at quarter resolution (cheaper).
NVENC_MULTIPASS = os.getenv("MODAL_NVENC_MULTIPASS", "fullres")
# uhq or hq. ffmpeg spells them -tune uhq/hq; PyNvVideoCodec wants uhq/high_quality.
NVENC_TUNING = os.getenv("MODAL_NVENC_TUNING", "uhq")
# CQ is a file-size choice once the bitrate ceiling below is lifted: on the reference
# Blu-ray CQ 18 ~= 80 Mbps (VMAF 94.3) and CQ 24 ~= 35 Mbps (VMAF 91.3). 20 sits between.
NVENC_CQ = os.getenv("MODAL_NVENC_CQ", "20")
# Without an explicit level the driver picks one per session -- 5.0 or 6.0 for the same
# input -- and each brings a different default VBV ceiling (~20 vs ~48 Mbps). That was
# the "same job, 2.4x bigger file" bug. 5.1 High tier allows 160 Mbps and is the level
# 4K TVs and players decode. It only fits outputs up to 8,912,896 luma samples (4096x2176);
# _hevc_level() leaves larger outputs to the driver. "" leaves every output to the driver.
NVENC_LEVEL = os.getenv("MODAL_NVENC_LEVEL", "5.1")
# The VBV ceiling CQ is allowed to reach, in Mbit/s (buffer = 1 s at that rate, which
# also fits Level 5.0 High's CPB limit). PyNvVideoCodec
# zeroes maxBitRate whenever `cq` is set and the driver then substitutes its own ~32 Mbps
# ceiling at 5.1 -- which held every encode below what CQ asked for (CQ 18 and CQ 24 came
# out the same size). It is restored with Reconfigure() before the first frame.
NVENC_MAX_MBPS = int(os.getenv("MODAL_NVENC_MAX_MBPS", "100"))
NVENC_AQ_STRENGTH = os.getenv("MODAL_NVENC_AQ_STRENGTH", "10")
NVENC_BFRAMES = os.getenv("MODAL_NVENC_BFRAMES", "5")
NVENC_REFS = os.getenv("MODAL_NVENC_REFS", "5")
# Split-Frame Encoding stripes each frame across the GPU's several NVENC engines. A
# single session is otherwise capped at one engine's throughput no matter how many the
# card has (NVENC Application Note, SDK 13). HEVC/AV1 only. 0=auto, 2/3/4=forced N-way,
# 15=off. Measured standalone at 4K with production args: off 20.2 fps, 3-way 27.9.
NVENC_SFE = os.getenv("MODAL_NVENC_SFE", "")
# Feed NVENC straight from CUDA memory (PyNvVideoCodec) instead of piping 4K rawvideo to
# a second ffmpeg. Measured on RTX PRO 6000 at 4K: 35 fps vs 19.5 for the identical
# quality point (p6 + fullres), because the 24.9 MB/frame host round-trip disappears.
# This is what NVEncC does and why a consumer 4070 beats our pipeline.
#
# Was briefly disabled on 2026-08-18 because it emitted alternating-column striping on
# every frame. That was not this path being wrong -- it was the missing
# torch.cuda.synchronize() before Encode(), fixed in _flush below. Turning this off is a
# ~6x throughput cut, so do not reach for it as a workaround; run
# scripts/probe_p010_encode.py instead, which reproduces the class of bug in minutes.
GPU_ENCODER = os.getenv("MODAL_GPU_ENCODER", "1") == "1"
# The last host round-trip: decode in-process with NVDEC so frames reach VSR as CUDA
# tensors instead of crossing a rawvideo pipe from a decode subprocess. The pipe carries
# *input*-sized frames and already measures near-free (decode-wait ~1%), so this buys
# architecture completeness rather than throughput. Falls back to the piped decoder for
# any input NVDEC cannot handle.
GPU_DECODER = os.getenv("MODAL_GPU_DECODER", "1") == "1"
# Parallel NVENC sessions for one video. One session at the quality point above is the
# pipeline's ceiling (~38 fps at 4K), and the RTX PRO 6000 has four NVENC engines that
# independent sessions use concurrently. Inputs of at least SEGMENTED_MIN_SECONDS are
# cut at source keyframes into segments of up to SEGMENT_SECONDS; segment i goes to
# session i mod N, each segment is muxed to its own mp4 on local disk, and ffmpeg's
# concat demuxer joins them. Measured 2026-10-04 (docs/PERF-HISTORY.md): 4 pipelines
# 82.8 fps against 40.0 for one, all four streams pixel-clean.
#
# Static assignment, not a work queue, keeps the output byte-identical run to run: a
# session's rate control carries across its segments, so which segments it saw must not
# depend on scheduling. Segmenting also bounds memory: FFmpegMuxer holds every packet in
# RAM until Finalize(), which for one muxer per film was ~78 Mbps x duration.
NVENC_SESSIONS = max(1, int(os.getenv("MODAL_NVENC_SESSIONS", "4")))
SEGMENT_SECONDS = float(os.getenv("MODAL_SEGMENT_SECONDS", "30"))
# Shorter inputs keep the unsegmented path: four CreateEncoder calls cost ~3 s, which a
# short clip does not earn back, and the in-process NVDEC path stays in use for them.
SEGMENTED_MIN_SECONDS = float(os.getenv("MODAL_SEGMENTED_MIN_SECONDS", "30"))
# CreateEncoder with an explicit level fails nvEncInitializeEncoder with error 8 at
# random -- 3/30 on a fresh container, 5/30 with a VSR effect loaded, 3/20 with three
# sessions alive (2026-10-04) -- and the next attempt almost always succeeds (one double
# failure in 80). Six attempts leave ~1e-5 before the no-level fallback.
NVENC_CREATE_ATTEMPTS = 6
MAX_PIXELS = 1024 * 1024 * 16
# Frames per inference batch, capped independently of output size.
#
# 1 is the measured optimum, not a workaround. Batching briefly looked like the cause of
# frame corruption; the real cause was the missing encoder sync in _flush, and with that
# fixed a batch of 2 is equally clean (verified 2026-08-19: Laplacian 1.07, 301/301
# frames). Batching just does not pay -- warm on the reference clip, batch=1 measured
# 56.0 fps against batch=2's 53.2, because a larger batch makes the encoder wait on a
# longer run of inference rather than overlapping with it.
MAX_BATCH = int(os.getenv("MODAL_MAX_BATCH", "1")) or None
MAX_OUTPUT_EDGE = 16384
MAX_VSR_EDGE = 15360
# Largest output TrueHDR was verified at (scripts/probe_truehdr.py `sizes`, 2026-10-04).
MAX_HDR_OUTPUT_PIXELS = 8192 * 4320
JOBS_DIR = Path("/jobs")
# One GPU job's time limit. Frame generation doubles the frames to encode: a 3 h 8 min
# 1080p30 event is 676,000 output frames, about 3 h at the 62 fps measured for HDR10.
WORKER_TIMEOUT_SECONDS = 6 * 3600
# Modal's maximum. A parts upload's call waits for the worker, and its clock also runs while the
# worker is queued for a GPU. The worker's own limit ends a job that hangs.
UPLOAD_JOB_TIMEOUT_SECONDS = 24 * 3600


class UpscaleType(str, Enum):
    SCALE_BY = "scale by multiplier"
    TARGET_DIMENSIONS = "target dimensions"


# nvvfx.VideoSuperRes.QualityLevel groups its models into families. The upscale families
# change resolution; DENOISE/DEBLUR are same-resolution restoration passes, which is why
# they are only valid as `preprocess`. All 19 were probed working on RTX-PRO-6000 /
# driver 580.95.05 — see the verification protocol in CLAUDE.md.
UPSCALE_QUALITIES = frozenset(
    {"BICUBIC", "LOW", "MEDIUM", "HIGH", "ULTRA"}
    | {f"HIGHBITRATE_{level}" for level in ("LOW", "MEDIUM", "HIGH", "ULTRA")}
)
SAME_RES_QUALITIES = frozenset(
    {f"DENOISE_{level}" for level in ("LOW", "MEDIUM", "HIGH", "ULTRA")}
    | {f"DEBLUR_{level}" for level in ("LOW", "MEDIUM", "HIGH", "ULTRA")}
)


class UpscaleOnlyError(ValueError):
    """Raised when requested dimensions are smaller than input dimensions."""


class OutputDimensionExceededError(ValueError):
    """Raised when requested dimensions exceed the maximum allowed edge."""


class OutputIntegrityError(RuntimeError):
    """Raised when super-resolution output is corrupted (NaN/Inf or collapsed channel)."""


class PlannedDimensions:
    __slots__ = ("output_width", "output_height", "sr_width", "sr_height")

    def __init__(self, output_width: int, output_height: int, sr_width: int, sr_height: int) -> None:
        self.output_width = output_width
        self.output_height = output_height
        self.sr_width = sr_width
        self.sr_height = sr_height

    @property
    def is_hybrid(self) -> bool:
        return (self.output_width, self.output_height) != (self.sr_width, self.sr_height)

    def __repr__(self) -> str:
        return (
            f"PlannedDimensions(output_width={self.output_width}, output_height={self.output_height}, "
            f"sr_width={self.sr_width}, sr_height={self.sr_height})"
        )


VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"}

# Video output containers and their media types. mp4 is the default and its output is
# unchanged; mkv is written by mkvmerge and copies audio, subtitles, chapters and
# attachments from the source as they are (see _mux_matroska).
OUTPUT_CONTAINERS = {"mp4": "video/mp4", "mkv": "video/x-matroska"}


def _normalize_container(raw_container: str | None) -> str:
    normalized = (raw_container or "mp4").strip().lower()
    if normalized not in OUTPUT_CONTAINERS:
        raise ValueError(
            f"Unsupported container: {raw_container}. Choose one of {sorted(OUTPUT_CONTAINERS)}."
        )
    return normalized


# Frame generation (nvvfx.VideoFrameGeneration) puts one generated frame between each
# pair of source frames, so the output runs at twice the source frame rate. The names
# are the SDK's three models. HIGH is the default by measurement (2026-12-20, 1080p30
# MMA, scripts/probe_frame_generation.py): closest to the real in-between frame, and the
# only model whose shot-change detection held back all ten cuts and dissolves of the
# clip; MEDIUM generated a morph across four of them. It costs 5.8 ms per frame at
# 1080p against 1.4 for MEDIUM, far below the encoder's share.
FRAME_GENERATION_MODES = ("LOW", "MEDIUM", "HIGH")
FRAME_GENERATION_DEFAULT = "HIGH"
FRAME_MULTIPLIER = 2


class FrameGenerationRequestError(ValueError):
    """A frame-generation request that cannot be honoured (reported as HTTP 400)."""


def _normalize_frame_generation(raw_mode: str | None) -> str | None:
    """None for off; else the model name. "on" and "2x" select the default model."""
    normalized = (raw_mode or "").strip().upper()
    if normalized in ("", "OFF"):
        return None
    if normalized in ("ON", "2X"):
        return FRAME_GENERATION_DEFAULT
    if normalized not in FRAME_GENERATION_MODES:
        raise ValueError(
            f"Unsupported frame_generation: {raw_mode}. Choose on, off or one of "
            f"{list(FRAME_GENERATION_MODES)}."
        )
    return normalized


def _normalize_strength(raw_strength: float, name: str = "strength") -> float:
    """VideoSuperRes effect strength: 1.0 is the full effect, lower values blend it back."""
    strength = float(raw_strength)
    if not 0.0 <= strength <= 1.0:  # also false for NaN
        raise ValueError(f"{name} must be between 0.0 and 1.0, got {raw_strength}.")
    return strength


def _normalize_resize_type(raw_resize_type: str) -> UpscaleType:
    normalized = raw_resize_type.strip().lower()
    alias_map = {
        UpscaleType.SCALE_BY.value: UpscaleType.SCALE_BY,
        "scale_by": UpscaleType.SCALE_BY,
        "scale-by": UpscaleType.SCALE_BY,
        "scale": UpscaleType.SCALE_BY,
        UpscaleType.TARGET_DIMENSIONS.value: UpscaleType.TARGET_DIMENSIONS,
        "target_dimensions": UpscaleType.TARGET_DIMENSIONS,
        "target-dimensions": UpscaleType.TARGET_DIMENSIONS,
        "target": UpscaleType.TARGET_DIMENSIONS,
    }
    if normalized not in alias_map:
        raise ValueError(f"Unsupported resize type: {raw_resize_type}")
    return alias_map[normalized]


def _normalize_quality(raw_quality: str) -> str:
    """Validate a QualityLevel name without importing nvvfx (the web tier has no GPU image)."""
    normalized = raw_quality.strip().upper().replace("-", "_")
    if normalized not in UPSCALE_QUALITIES and normalized not in SAME_RES_QUALITIES:
        raise ValueError(
            f"Unsupported quality: {raw_quality}. Choose one of "
            f"{sorted(UPSCALE_QUALITIES | SAME_RES_QUALITIES)}."
        )
    return normalized


def _aligned_dimension(size: int) -> int:
    return max(8, round(size / 8) * 8)


def plan_dimensions(
    input_width: int,
    input_height: int,
    resize_type: str,
    scale: float,
    width: int,
    height: int,
    keep_aspect_ratio: bool = True,
) -> PlannedDimensions:
    selected_type = _normalize_resize_type(resize_type)

    if selected_type == UpscaleType.SCALE_BY:
        if scale < 1.0:
            raise ValueError("Scale must be >= 1.0 when resize_type is scale by multiplier.")
        raw_w = input_width * scale
        raw_h = input_height * scale
    else:
        if width < 1 or height < 1:
            raise ValueError("Output dimensions must be positive.")
        if keep_aspect_ratio:
            ratio = min(width / input_width, height / input_height)
            raw_w = input_width * ratio
            raw_h = input_height * ratio
        else:
            raw_w = width
            raw_h = height

    output_width = _aligned_dimension(int(round(raw_w)))
    output_height = _aligned_dimension(int(round(raw_h)))

    if output_width < input_width or output_height < input_height:
        raise UpscaleOnlyError(
            f"Upscaling only: requested output {output_width}x{output_height} is smaller than input {input_width}x{input_height}."
        )

    if output_width > MAX_OUTPUT_EDGE or output_height > MAX_OUTPUT_EDGE:
        raise OutputDimensionExceededError(
            f"Output dimension exceeds maximum supported edge of {MAX_OUTPUT_EDGE} (got {output_width}x{output_height})."
        )

    if output_width > MAX_VSR_EDGE or output_height > MAX_VSR_EDGE:
        sr_scale = min(MAX_VSR_EDGE / output_width, MAX_VSR_EDGE / output_height)
        sr_w = _aligned_dimension(int(round(output_width * sr_scale)))
        sr_h = _aligned_dimension(int(round(output_height * sr_scale)))
        if sr_w > MAX_VSR_EDGE:
            sr_w = (MAX_VSR_EDGE // 8) * 8
        if sr_h > MAX_VSR_EDGE:
            sr_h = (MAX_VSR_EDGE // 8) * 8
    else:
        sr_w = output_width
        sr_h = output_height

    return PlannedDimensions(
        output_width=output_width,
        output_height=output_height,
        sr_width=sr_w,
        sr_height=sr_h,
    )



def _integrity_stats(input_frame, output_frame, valid=None):
    """[valid, 3 input channel means, 3 output channel means] as one CUDA tensor.

    Kept on the GPU so a frame's checks cost one device->host read in total
    (_check_frame_integrity): each .item() is a host sync, and the four segment threads
    share the legacy stream. `valid` defaults to "output is finite"; TrueHDR passes its
    alpha check, since its integer codes cannot be NaN.
    """
    import torch

    if valid is None:
        valid = torch.isfinite(output_frame).all()
    return torch.cat([
        valid.reshape(1).to(torch.float32),
        input_frame.float().mean(dim=(-2, -1))[:3],
        output_frame.float().mean(dim=(-2, -1))[:3],
    ])


def _check_frame_integrity(stats, out_width: int, out_height: int,
                           stage: str = "Super-resolution") -> None:
    """Raise on non-finite output or a collapsed channel; `stats` from _integrity_stats.

    `stats` may hold several stages' 7-value blocks back to back (VSR, then TrueHDR),
    read back in one transfer; `stage` then names them in order, separated by "+".
    """
    import torch

    values = stats.tolist() if torch.is_tensor(stats) else list(stats)
    stages = stage.split("+")
    channel_names = ["Red", "Green", "Blue"]
    for block, name in enumerate(stages):
        valid, *means = values[7 * block:7 * block + 7]
        if not valid:
            what = "invalid RGB10A2 words (alpha bits not 3)" if name == "TrueHDR" else \
                "non-finite values (NaN or Inf)"
            raise OutputIntegrityError(f"{name} produced {what} at {out_width}x{out_height}.")
        for c in range(3):
            in_m, out_m = means[c], means[3 + c]
            if in_m >= 0.01 and (out_m < 0.001 or out_m / (in_m + 1e-7) < 0.01):
                raise OutputIntegrityError(
                    f"{name} output corrupt: {channel_names[c]} channel collapsed "
                    f"(input mean {in_m:.4f}, output mean {out_m:.4f}) at {out_width}x{out_height}."
                )


def _batch_size_for_output(output_width: int, output_height: int) -> int:
    out_pixels = output_width * output_height
    size = max(1, MAX_PIXELS // out_pixels)
    return min(size, MAX_BATCH) if MAX_BATCH else size


def _is_video(input_name: str, mime_type: str | None) -> bool:
    extension = Path(input_name).suffix.lower()
    return extension in VIDEO_EXTENSIONS or (mime_type or "").lower().startswith("video/")
