import asyncio
import contextlib
import os
import shutil
import subprocess
import tempfile
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import modal

from rtx_vsr import web_uploads
from rtx_vsr.codecs import (
    _SWS_MATRIX,
    _encoder_works,
    _ffmpeg_decode_command,
    _hevc_level,
    _nvenc_encoder_kwargs,
    _probe_decode_hints,
)
from rtx_vsr.config import (
    GPU_DECODER,
    GPU_ENCODER,
    GPU_TYPE,
    JOBS_DIR,
    MAX_BATCH,
    MAX_OUTPUT_EDGE,
    NVENC_AQ_STRENGTH,
    NVENC_BFRAMES,
    NVENC_CQ,
    NVENC_LEVEL,
    NVENC_MAX_MBPS,
    NVENC_MULTIPASS,
    NVENC_PRESET,
    NVENC_REFS,
    NVENC_SESSIONS,
    NVENC_SFE,
    NVENC_TUNING,
    SAME_RES_QUALITIES,
    SEGMENT_SECONDS,
    SEGMENTED_MIN_SECONDS,
    UPSCALE_QUALITIES,
    WORKER_CONCURRENCY,
    WORKER_CPU,
    WORKER_MAX_CONTAINERS,
    OutputDimensionExceededError,
    OutputIntegrityError,
    PlannedDimensions,
    UpscaleOnlyError,
    UpscaleType,
    _is_video,
    _normalize_container,
    _normalize_quality,
    _normalize_resize_type,
    _normalize_strength,
    plan_dimensions,
)
from rtx_vsr.containers import ContainerRequestError
from rtx_vsr.effects import _EffectsMixin
from rtx_vsr.hdr import (
    HDR_VUI_BSF,
    RGB10A2_ALPHA,
    SDR_VUI_BSF,
    HdrRequestError,
    HdrSettings,
    _HdrLightLevels,
    _hdr10_to_p010,
    _pq_nits_table,
    _remux_color_args,
    _rgb10a2_alpha_ok,
    _rgb_to_p010,
    _unpack_rgb10a2,
    cll_sei_values,
    hdr10_sei_nals,
    insert_sei_before_irap_slice,
    parse_hdr_settings,
    patch_cll_sei,
)
from rtx_vsr.uploads import check_complete
from rtx_vsr.video import _VideoMixin
from rtx_vsr.video_gpu import _VideoGpuMixin
from rtx_vsr.video_segmented import _VideoSegmentedMixin

__all__ = (
    "app",
    "web_image",
    "gpu_image",
    "jobs_volume",
    "UpscaleWorker",
    "run_from_upload",
    "api",
    "DRIVER_VERSION",
    "VERIFIED_HOST_DRIVERS",
    "_warn_on_driver_mismatch",
    "NVENC_MAX_MBPS",
    "UPSCALE_QUALITIES",
    "SAME_RES_QUALITIES",
    "UpscaleType",
    "UpscaleOnlyError",
    "OutputDimensionExceededError",
    "OutputIntegrityError",
    "PlannedDimensions",
    "ContainerRequestError",
    "HdrRequestError",
    "HdrSettings",
    "_normalize_container",
    "_normalize_strength",
    "_normalize_resize_type",
    "_normalize_quality",
    "parse_hdr_settings",
    "hdr10_sei_nals",
    "insert_sei_before_irap_slice",
    "cll_sei_values",
    "patch_cll_sei",
    "_remux_color_args",
    "SDR_VUI_BSF",
    "HDR_VUI_BSF",
    "plan_dimensions",
    "_hevc_level",
    "_rgb_to_p010",
    "RGB10A2_ALPHA",
    "_unpack_rgb10a2",
    "_rgb10a2_alpha_ok",
    "_pq_nits_table",
    "_HdrLightLevels",
    "_hdr10_to_p010",
    "_SWS_MATRIX",
    "_probe_decode_hints",
    "_ffmpeg_decode_command",
    "_nvenc_encoder_kwargs",
)


# MODAL_APP_NAME lets a benchmark variant (e.g. a different GPU) deploy alongside the
# production app instead of replacing it. Both share the jobs Volume, which is safe
# because job ids are unique.
app = modal.App(os.getenv("MODAL_APP_NAME", "rtx-media-upscaler"))


# RTX Video Super Resolution is an NGX feature. The nvidia-vfx wheel bundles the
# NGX *snippet* but its runtime dlopens the driver-side libnvidia-ngx.so.1, which
# Modal's container runtime does not inject. Without it NvVFX_Load fails with
# "effect has not been properly initialized" (NVCV_ERR_INITIALIZATION, -12) on
# every GPU type. So we install that one library from the matching driver package.
# Keep this in sync with the host driver reported by nvidia-smi.
DRIVER_VERSION = "580.95.05"
# Host drivers on which the verification protocol (docs/VERIFICATION.md) passed,
# keyed by the NGX library version they were verified with. A new DRIVER_VERSION
# starts with no entry: only a host on that same driver is trusted until the
# protocol passes on another host driver and it is added under the new key.
VERIFIED_HOST_DRIVERS: dict[str, frozenset[str]] = {
    "580.95.05": frozenset({"610.57.04", "620.70.06"}),
}
DRIVER_RUN_URL = (
    f"https://us.download.nvidia.com/XFree86/Linux-x86_64/{DRIVER_VERSION}"
    f"/NVIDIA-Linux-x86_64-{DRIVER_VERSION}.run"
)

# Pinned to a month-end autobuild: BtbN prunes the daily tags but keeps every month-end
# release (back to 2024-11 as of 2026-10), whereas the `latest` tag is rebuilt daily and
# would silently swap the NVENC SDK under the next image build. The checksum makes any
# change to the artifact fail the build instead of degrading to libx264 at runtime.
FFMPEG_URL = (
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/autobuild-2026-09-30-13-08"
    "/ffmpeg-n8.1.3-9-g29e619e767-linux64-gpl-8.1.tar.xz"
)
FFMPEG_SHA256 = "97ce978979194b5cf7e06a5e68020dbdaa7a4f3294c5452b6a1bc347100dbb79"

# The web tier only moves bytes, so it stays off the GPU image entirely.
# mkvmerge for container=mkv, from https://mkvtoolnix.download (the author's repository,
# which keeps every release since v77 for bookworm). The key is checked by hash, so the
# image build fails if it is ever replaced.
MKVTOOLNIX_VERSION = "104.0-0~debian12bunkus01"
MKVTOOLNIX_KEY_URL = "https://mkvtoolnix.download/gpg-pub-moritzbunkus.gpg"
MKVTOOLNIX_KEY_SHA256 = "7e1f8b41cfdce8b241dcd80814d55e9d78c4cdab04d8dcba2e3cd6ea55454dc0"

web_image = (
    modal.Image.debian_slim(python_version="3.12")
    .uv_pip_install(
        "fastapi[standard]==0.141.1",
        "python-multipart==0.0.32",
    )
    .add_local_python_source("rtx_vsr")
)

gpu_image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("curl", "xz-utils", "libsm6", "libxext6", "libxrender1", "libglib2.0-0")
    .run_commands(
        # Driver-side NGX library (see DRIVER_VERSION above).
        f"curl -fsSL -o /tmp/nv.run {DRIVER_RUN_URL}",
        "sh /tmp/nv.run --extract-only --target /tmp/nvx",
        f"cp /tmp/nvx/libnvidia-ngx.so.{DRIVER_VERSION} /usr/lib/x86_64-linux-gnu/",
        f"ln -sf /usr/lib/x86_64-linux-gnu/libnvidia-ngx.so.{DRIVER_VERSION}"
        " /usr/lib/x86_64-linux-gnu/libnvidia-ngx.so.1",
        "ldconfig",
        "rm -rf /tmp/nv.run /tmp/nvx",
        # Debian's ffmpeg 5.x works but has no av1_nvenc. Use the pinned n8.1 build.
        # Do NOT move this to "master-latest": those builds link nv-codec-headers
        # for Video Codec SDK 13.1.15, which requires driver 610.0+. On this host
        # (580.95.05) every NVENC encoder then fails to initialise and the worker
        # silently falls back to CPU libx264. n8.1 targets an SDK the driver supports.
        f"curl -fsSL -o /tmp/ff.tar.xz {FFMPEG_URL}",
        f"echo '{FFMPEG_SHA256}  /tmp/ff.tar.xz' | sha256sum -c -",
        "mkdir -p /opt/ffmpeg",
        "tar -xJf /tmp/ff.tar.xz -C /opt/ffmpeg --strip-components=1",
        "cp /opt/ffmpeg/bin/ffmpeg /opt/ffmpeg/bin/ffprobe /usr/local/bin/",
        "rm -rf /tmp/ff.tar.xz /opt/ffmpeg",
        "ffmpeg -version",
    )
    .uv_pip_install(
        "numpy==2.5.2",
        "opencv-python-headless==5.0.0.93",
        "pillow==12.3.0",
        "torch==2.13.0",
        "nvidia-vfx==0.2.0.0",
        "PyNvVideoCodec==2.2.3",
    )
    # mkvmerge writes the optional Matroska output (container=mkv). From the MKVToolNix
    # author's own apt repository, pinned: Debian bookworm ships v74, which does not see
    # mp4 timed-text (mov_text) subtitles at all and dropped that track without a word
    # (probed 2026-11-25). A late layer, so the driver, ffmpeg and wheel layers stay cached.
    .run_commands(
        "mkdir -p /etc/apt/keyrings",
        f"curl -fsSL -o /etc/apt/keyrings/mkvtoolnix.gpg {MKVTOOLNIX_KEY_URL}",
        f"echo '{MKVTOOLNIX_KEY_SHA256}  /etc/apt/keyrings/mkvtoolnix.gpg' | sha256sum -c -",
        "echo 'deb [signed-by=/etc/apt/keyrings/mkvtoolnix.gpg]"
        " https://mkvtoolnix.download/debian/ bookworm main'"
        " > /etc/apt/sources.list.d/mkvtoolnix.list",
        "apt-get update",
        f"apt-get install -y --no-install-recommends mkvtoolnix={MKVTOOLNIX_VERSION}",
        "rm -rf /var/lib/apt/lists/*",
        "mkvmerge --version",
    )
    # NVENC_PRESET is read again at container import, where the deploying shell's
    # environment does not exist. Bake it into the image or the container silently
    # falls back to the default and a preset experiment measures nothing.
    .env({
        "MODAL_NVENC_PRESET": NVENC_PRESET,
        "MODAL_NVENC_MULTIPASS": NVENC_MULTIPASS,
        "MODAL_NVENC_CQ": NVENC_CQ,
        "MODAL_NVENC_TUNING": NVENC_TUNING,
        "MODAL_NVENC_LEVEL": NVENC_LEVEL,
        "MODAL_NVENC_MAX_MBPS": str(NVENC_MAX_MBPS),
        "MODAL_NVENC_AQ_STRENGTH": NVENC_AQ_STRENGTH,
        "MODAL_NVENC_BFRAMES": NVENC_BFRAMES,
        "MODAL_NVENC_REFS": NVENC_REFS,
        "MODAL_NVENC_SFE": NVENC_SFE,
        "MODAL_GPU_ENCODER": "1" if GPU_ENCODER else "0",
        "MODAL_GPU_DECODER": "1" if GPU_DECODER else "0",
        "MODAL_MAX_BATCH": str(MAX_BATCH or 0),
        "MODAL_NVENC_SESSIONS": str(NVENC_SESSIONS),
        "MODAL_SEGMENT_SECONDS": str(SEGMENT_SECONDS),
        "MODAL_SEGMENTED_MIN_SECONDS": str(SEGMENTED_MIN_SECONDS),
    })
    .add_local_python_source("rtx_vsr")
)


jobs_volume = modal.Volume.from_name("rtx-upscaler-jobs", create_if_missing=True)
# upload_id -> {"call_id", "job_id"} of the job submitted from it. A caller that lost the
# answer to `POST /upscale` sends it again; the replay returns the same call instead of
# a second paid GPU run. Shared by the bench apps, which is safe: upload ids are unique.
submits = modal.Dict.from_name("rtx-upscaler-submits", create_if_missing=True)


def _warn_on_driver_mismatch() -> None:
    """Log host NVIDIA driver status, warning only for unverified host drivers."""
    result = subprocess.run(
        ["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"],
        capture_output=True,
        text=True,
        check=False,
    )
    host_version = result.stdout.strip().splitlines()[0].strip() if result.stdout.strip() else ""
    if not host_version:
        return
    verified = VERIFIED_HOST_DRIVERS.get(DRIVER_VERSION, frozenset())
    if host_version == DRIVER_VERSION or host_version in verified:
        print(
            f"host NVIDIA driver {host_version} is verified with "
            f"libnvidia-ngx from {DRIVER_VERSION}."
        )
        return
    print(
        f"WARNING: host NVIDIA driver is {host_version}, which is not on the verified "
        f"list; this image bundles libnvidia-ngx from {DRIVER_VERSION}. If "
        f"super-resolution fails with NvVFX_Load error -12, set "
        f'DRIVER_VERSION = "{host_version}" and redeploy; if the verification '
        f'protocol passes, add it under "{DRIVER_VERSION}" in VERIFIED_HOST_DRIVERS.'
    )


@app.cls(
    image=gpu_image,
    gpu=GPU_TYPE,
    # A feature film at ~80 fps is ~40 min of encoding; 3 h leaves room for long inputs
    # and the slower unsegmented fallbacks.
    timeout=3 * 3600,
    # NVDEC and NVENC both hand frames back through CPU-side swscale conversions
    # (nv12->rgb24 in, rgb24->p010 out) that run concurrently with inference. Those
    # conversions once capped 4K throughput at 4 cores, but that was before NVDEC decode
    # landed. Re-measured at 4K: cpu=4 and cpu=6 both hold ~12.3 fps with decode-wait 1%,
    # while cpu=12 measured *slower* (11.7 fps) and costs 15% more per frame. 6 keeps
    # margin for larger outputs, where swscale work scales with pixel count.
    cpu=WORKER_CPU,
    memory=24576,
    volumes={JOBS_DIR.as_posix(): jobs_volume},
    scaledown_window=120,
    max_containers=WORKER_MAX_CONTAINERS,
)
@modal.concurrent(max_inputs=WORKER_CONCURRENCY)
class UpscaleWorker(_EffectsMixin, _VideoGpuMixin, _VideoSegmentedMixin, _VideoMixin):
    @modal.enter()
    def warm(self) -> None:
        """Pay CUDA init and encoder probing once per container, not once per request."""
        import nvvfx  # noqa: F401
        import torch

        torch.zeros(1, device="cuda")
        _warn_on_driver_mismatch()
        self.encoder = next(
            (enc for enc in ("hevc_nvenc", "h264_nvenc") if _encoder_works(enc)),
            "libx264",
        )
        if self.encoder == "libx264":
            print(
                "WARNING: no NVENC encoder available, falling back to CPU libx264. "
                "Video encoding will be much slower. Check that FFMPEG_URL points at a "
                "build whose NVENC SDK supports the host driver."
            )
        # UHQ tuning is an SDK 12.2+ HEVC feature, but whether this ffmpeg build exposes
        # the tune name varies, so probe instead of assuming.
        self.encoder_tune = None
        if self.encoder == "hevc_nvenc" and _encoder_works(self.encoder, ("-tune", NVENC_TUNING)):
            self.encoder_tune = NVENC_TUNING
        # Multi-reference frames (NVEncC's --ref) likewise depend on the build and the
        # card's NVENC generation, so probe rather than assume.
        self.encoder_refs = self.encoder.endswith("_nvenc") and _encoder_works(
            self.encoder, ("-refs", NVENC_REFS)
        )
        print(
            f"Selected video encoder: {self.encoder} (tune={self.encoder_tune or 'none'}, "
            f"preset={NVENC_PRESET}, cq={NVENC_CQ}, multipass={NVENC_MULTIPASS}, "
            f"level={NVENC_LEVEL}, maxrate={NVENC_MAX_MBPS}M, "
            f"refs={NVENC_REFS if self.encoder_refs else 'default'})"
        )
        mkvmerge = shutil.which("mkvmerge")
        print(
            "Matroska muxer: "
            + (subprocess.run([mkvmerge, "--version"], capture_output=True, text=True).stdout.strip()
               if mkvmerge else "none (container=mkv requests will be rejected)")
        )
        # Cached effect instances keyed by (thread, role) -> (settings key, effect). Three
        # roles exist: the upscale pass, the optional same-resolution preprocess pass, and
        # TrueHDR for HDR10 output.
        #
        # The cache is per *thread*, not per container, because Modal runs concurrent
        # inputs as separate threads sharing one instance. An nvvfx effect must not be
        # shared across them: Run() is not reentrant, and the effect reuses one internal
        # DLPack output buffer between calls (the same trap the mandatory .clone() in
        # _upscale_rgb_batch guards against). Two jobs sharing one effect would interleave
        # into each other's output. Per-thread instances keep the reuse benefit without
        # the race.
        self._sr_cache: dict[tuple[int, str], tuple[tuple, object]] = {}
        self._sr_stacks: dict[int, contextlib.ExitStack] = {}
        self._sr_lock = threading.Lock()
        # Serializes Volume reload/commit across concurrent inputs (see run()).
        self._volume_lock = threading.Lock()
        self._active_jobs = 0
        # Worker threads of the parallel encoder. Persistent, so each keeps its VSR
        # effect in the per-thread cache above from one job to the next.
        self._segment_pool = ThreadPoolExecutor(
            max_workers=NVENC_SESSIONS, thread_name_prefix="nvenc-session"
        )
        # One segmented job at a time per container: two jobs interleaving their
        # submissions could each hold part of the pool while waiting for the rest (a
        # deadlock until the timeout), and they would compete for the same four engines.
        self._segment_job_lock = threading.Lock()

    @modal.exit()
    def teardown(self) -> None:
        self._segment_pool.shutdown(wait=True, cancel_futures=True)
        self._close_sr()

    @modal.method()
    def run(
        self,
        job_id: str,
        input_name: str,
        mime_type: str | None,
        resize_type: str,
        scale: float,
        width: int,
        height: int,
        quality: str,
        keep_aspect_ratio: bool = True,
        preprocess: str | None = None,
        truehdr: str = "",
        master_display: str = "",
        max_cll: str = "",
        container: str = "mp4",
        strength: float = 1.0,
        preprocess_strength: float = 1.0,
    ) -> dict[str, str]:
        self._logged_hybrid = False
        self._logged_preprocess = False
        job_dir = JOBS_DIR / job_id
        input_path = job_dir / f"input{Path(input_name).suffix or '.bin'}"

        # A reload re-materializes the whole mount, so it must not run while another job
        # on this container is mid-flight: that job's scratch files under /jobs (input,
        # ffmpeg.log, partial output) are local-only until commit, and a reload wipes
        # them. Measured, not theorized — see MODAL_WORKER_CONCURRENCY in CLAUDE.md.
        # With the default concurrency of 1 this is exactly the old unconditional reload.
        with self._volume_lock:
            if self._active_jobs == 0:
                jobs_volume.reload()
            self._active_jobs += 1
        try:
            if not input_path.exists():
                raise FileNotFoundError(f"Input for job {job_id} is missing.")
        except BaseException:
            with self._volume_lock:
                self._active_jobs -= 1
            raise

        stem = Path(input_name).stem
        args = (
            input_path, job_dir, stem, resize_type, scale, width, height, quality,
            keep_aspect_ratio, preprocess,
        )
        # Video intermediates (the video-only stream, ffmpeg logs) live on local disk and
        # never reach the Volume. This is also the first step towards the scratch-off-Volume
        # prerequisite for MODAL_WORKER_CONCURRENCY > 1.
        scratch_dir = Path(tempfile.mkdtemp(prefix=f"rtx-{job_id}-"))
        try:
            # Plain strings in, parsed here as well as in the web tier, so a direct
            # run.remote() (scripts/verify_roundtrip.py) gets the same validation.
            try:
                hdr = parse_hdr_settings(truehdr, master_display, max_cll)
            except ValueError as exc:
                raise HdrRequestError(f"HDR10 request: {exc}") from None
            container = _normalize_container(container)
            effect = {
                "strength": _normalize_strength(strength),
                "preprocess_strength": _normalize_strength(
                    preprocess_strength, "preprocess_strength"
                ),
            }
            if _is_video(input_name, mime_type):
                output_name, media_type = self._upscale_video(
                    *args, scratch_dir=scratch_dir, hdr=hdr, container=container, **effect
                )
            elif hdr is not None:
                raise HdrRequestError("HDR10 request: TrueHDR output is for video inputs only.")
            elif container != "mp4":
                raise ContainerRequestError(
                    "Container request: container applies to video inputs only."
                )
            else:
                output_name, media_type = self._upscale_image(*args, **effect)
        except Exception:
            # /result cannot clean up after a failure (it learns the job id only from a
            # return), so drop the files here; a preemption keeps them for Modal's rerun.
            shutil.rmtree(job_dir, ignore_errors=True)
            raise
        else:
            input_path.unlink(missing_ok=True)
        finally:
            shutil.rmtree(scratch_dir, ignore_errors=True)
            import gc
            import torch

            gc.collect()
            torch.cuda.empty_cache()
            with self._volume_lock:
                self._active_jobs -= 1
                jobs_volume.commit()

        return {"job_id": job_id, "output_name": output_name, "media_type": media_type}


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


def _failure_detail(exc: BaseException) -> tuple[int, str]:
    """The HTTP status and detail for a failed job: 400 for a bad request, 500 otherwise."""
    msg = str(exc)
    if (
        isinstance(exc, (UpscaleOnlyError, OutputDimensionExceededError, HdrRequestError,
                         ContainerRequestError))
        or "HDR10 request:" in msg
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


# A parts upload is joined here, on a CPU container: a web request may last only 150 s, and
# the GPU would idle while several GB are copied. The call then waits for the worker, so its
# call id answers /status and /result exactly as a direct upload's call id does.
@app.function(image=web_image, timeout=3 * 3600 + 1800)
async def run_from_upload(upload_id: str, job_id: str, input_name: str, params: dict) -> dict:
    remote_input = f"/{job_id}/input{Path(input_name).suffix or '.bin'}"
    # Drop the joined input when the worker dies without cleaning up (killed, timed out,
    # failed in @modal.enter()); a preemption (KeyboardInterrupt) keeps it for Modal's rerun.
    try:
        await web_uploads.assemble_upload(jobs_volume, upload_id, remote_input)
        return await UpscaleWorker().run.remote.aio(job_id=job_id, input_name=input_name, **params)
    except Exception:
        await _cleanup_job_dir(job_id)
        raise


# The web tier talks to the Volume through its API, not a mount. With a mount, concurrent
# inputs share one view of the Volume: a /result reload() fails while another input has an
# upload open on it ("volume busy") and can drop other inputs' uncommitted writes. The
# API calls are atomic per file, so there is nothing to reload, commit, or serialize.
@app.function(
    image=web_image,
    timeout=900,
)
@modal.asgi_app(requires_proxy_auth=True)
@modal.concurrent(max_inputs=20)
def api():  # noqa: PLR0915 -- E1.13
    from urllib.parse import quote

    from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Response, UploadFile
    from fastapi.responses import JSONResponse, StreamingResponse

    web_app = FastAPI(
        title="RTX Media Upscaler",
        description="Submit an image/video, upscale it on an RTX GPU in Modal, then download the output.",
        version="2.0.0",
    )
    web_uploads.add_upload_routes(web_app, jobs_volume)

    @web_app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "gpu": GPU_TYPE}

    @web_app.post("/upscale")
    async def upscale(
        # Exactly one of the two: the file itself, or the id of a finished parts upload.
        file: UploadFile | None = File(None),
        upload_id: str = Form(""),
        resize_type: str = Form(UpscaleType.SCALE_BY.value),
        scale: float = Form(2.0),
        width: int = Form(1920),
        height: int = Form(1080),
        keep_aspect_ratio: bool = Form(True),
        # HIGHBITRATE_ULTRA rather than ULTRA: the standard family's artifact suppression
        # damages texture on sources that are soft but not heavily compressed. See CLAUDE.md.
        quality: str = Form("HIGHBITRATE_ULTRA"),
        preprocess: str = Form(""),
        # SDR->HDR10 (video only). Empty = SDR output, unchanged. "on" or NVEncC syntax
        # "contrast=102,saturation=102,middlegray=46,maxluminance=680[,debanding=off]";
        # master_display / max_cll take NVEncC's --master-display / --max-cll strings.
        # Empty max_cll = MaxCLL/MaxFALL measured per job and written into the stream.
        truehdr: str = Form(""),
        master_display: str = Form(""),
        max_cll: str = Form(""),
        # Video output container. mp4 (default, unchanged) or mkv, which copies the
        # source's audio, subtitles and chapters as they are.
        container: str = Form("mp4"),
        # VideoSuperRes effect strength, 0.0-1.0, for the upscale and the preprocess pass.
        strength: float = Form(1.0),
        preprocess_strength: float = Form(1.0),
    ):
        if (file is None) == (not upload_id):
            raise HTTPException(status_code=400, detail="Send exactly one of file and upload_id.")
        params = {
            "resize_type": resize_type, "scale": scale, "width": width, "height": height,
            "quality": quality, "keep_aspect_ratio": keep_aspect_ratio,
            "preprocess": preprocess or None, "truehdr": truehdr,
            "master_display": master_display, "max_cll": max_cll, "container": container,
            "strength": strength, "preprocess_strength": preprocess_strength,
        }
        upload = None
        if file is None:
            earlier = await _earlier_submit(upload_id)
            if earlier is not None:
                return earlier
            try:
                upload = await web_uploads.read_upload(jobs_volume, upload_id)
            except FileNotFoundError:
                # A racing replay may have submitted it and joined the parts meanwhile.
                if (earlier := await _earlier_submit(upload_id)) is not None:
                    return earlier
                raise HTTPException(status_code=404, detail="Unknown upload_id.") from None
            input_name, mime_type = upload[0]["filename"], None
        else:
            input_name, mime_type = file.filename or "upload.bin", file.content_type
        try:
            _validate_upscale_request(input_name, mime_type, params)
            if upload is not None:
                meta, listing = upload
                check_complete(listing, int(meta["size"]), int(meta["part_size"]))
        except ValueError as exc:
            if upload is not None and (earlier := await _earlier_submit(upload_id)) is not None:
                return earlier
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        job_id = uuid.uuid4().hex
        if file is None:
            # Reserve the upload first, so two replays racing each other start one job.
            if not await submits.put.aio(upload_id, {"job_id": job_id}, skip_if_exists=True):
                earlier = await _earlier_submit(upload_id)
                if earlier is not None:
                    return earlier
                raise HTTPException(status_code=409, detail="This upload is being submitted.")
            try:
                call = await run_from_upload.spawn.aio(
                    upload_id=upload_id,
                    job_id=job_id,
                    input_name=input_name,
                    params={"mime_type": None, **params},
                )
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

        remote_input = f"/{job_id}/input{Path(input_name).suffix or '.bin'}"

        # Starlette has already spooled the multipart body to a local temp file, so this
        # uploads from disk and a multi-GB file never lands in memory. The batch commits
        # on exit; the worker's reload() then sees it.
        stream = file.file
        stream.seek(0, os.SEEK_END)
        if stream.tell() == 0:
            raise HTTPException(status_code=400, detail="Uploaded file is empty.")
        stream.seek(0)
        async with jobs_volume.batch_upload.aio() as batch:
            batch.put_file(stream, remote_input)

        call = await UpscaleWorker().run.spawn.aio(
            job_id=job_id, input_name=input_name, mime_type=mime_type, **params
        )
        return {"call_id": call.object_id, "job_id": job_id}

    async def _earlier_submit(upload_id: str) -> dict | None:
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

    async def _outcome(call_id: str) -> tuple[str, object]:
        """("pending", None), ("done", result dict) or ("failed", exception); 404 when expired."""
        function_call = modal.FunctionCall.from_id(call_id)
        try:
            return "done", await function_call.get.aio(timeout=0)
        # OutputExpiredError subclasses TimeoutError, so it must be caught first.
        except modal.exception.OutputExpiredError:
            raise HTTPException(status_code=404, detail="Job result has expired.") from None
        except TimeoutError:
            return "pending", None
        # The control plane could not answer: the job itself may be fine, so a poller must
        # retry rather than read it as failed (and a DELETE must not skip the cleanup).
        except (modal.exception.ServiceError, modal.exception.ConnectionError) as exc:
            raise HTTPException(status_code=503, detail=f"Modal did not report the job: {exc}") from None
        except Exception as exc:  # noqa: BLE001
            return "failed", exc

    async def _output_size(job: dict) -> int | None:
        """The stored output's size, None once it was downloaded or cleaned up."""
        try:
            entries = await jobs_volume.listdir.aio(f"/{job['job_id']}/{job['output_name']}")
        except (FileNotFoundError, modal.exception.NotFoundError):
            entries = []
        return entries[0].size if entries else None

    @web_app.get("/status/{call_id}")
    async def status(call_id: str):
        state, outcome = await _outcome(call_id)
        body: dict[str, object] = {
            "status": state, "detail": "", "job_id": None, "output_name": None, "size": None,
        }
        if isinstance(outcome, BaseException):
            # code says which answer /result would give: 400 bad request, 500 failure.
            body["code"], body["detail"] = _failure_detail(outcome)
        elif isinstance(outcome, dict):
            body["job_id"], body["output_name"] = outcome["job_id"], outcome["output_name"]
            body["size"] = await _output_size(outcome)
        return body

    @web_app.get("/result/{call_id}")
    async def result(call_id: str, background_tasks: BackgroundTasks, keep: bool = False):
        state, job = await _outcome(call_id)
        if state == "pending":
            return JSONResponse(content={"status": "pending"}, status_code=202)
        if isinstance(job, BaseException):
            code, detail = _failure_detail(job)
            raise HTTPException(status_code=code, detail=detail) from job
        assert isinstance(job, dict)

        output_path = f"/{job['job_id']}/{job['output_name']}"
        size = await _output_size(job)
        if size is None:
            raise HTTPException(status_code=410, detail="Output already downloaded or cleaned up.")

        # read_file prefetches up to cpu_count() 8 MiB blocks ahead of the client (17 on
        # the probed web container, ~136 MiB per download). There is no hard memory limit
        # on this function, so that is extra billed memory while a download streams, not
        # an OOM risk.
        async def _stream():
            async for chunk in jobs_volume.read_file.aio(output_path):
                yield chunk

        # keep=true leaves the output for another download (a caller that resumes a broken
        # transfer, or a second app that reads it); DELETE /result removes it then.
        if not keep:
            background_tasks.add_task(_cleanup_job_dir, job["job_id"])
        filename = job["output_name"]
        ascii_name = filename.encode("ascii", "replace").decode().replace('"', "_")
        return StreamingResponse(
            _stream(),
            media_type=job["media_type"],
            headers={
                # Content-Length lets the client detect a truncated download.
                "Content-Length": str(size),
                "Content-Disposition": (
                    f'attachment; filename="{ascii_name}"; '
                    f"filename*=utf-8''{quote(filename)}"
                ),
            },
        )

    @web_app.delete("/result/{call_id}", status_code=204)
    async def delete_result(call_id: str):
        state, job = await _outcome(call_id)
        if state == "pending":
            raise HTTPException(status_code=409, detail="Job is still running.")
        # A failed job's files were removed when it failed, and a second DELETE finds none.
        if isinstance(job, dict):
            await _cleanup_job_dir(job["job_id"])
        return Response(status_code=204)

    return web_app


async def _cleanup_job_dir(job_id: str) -> None:
    await web_uploads.remove_if_present(jobs_volume, f"/{job_id}")
