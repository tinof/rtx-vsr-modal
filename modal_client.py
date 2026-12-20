import argparse
import concurrent.futures
import math
import mimetypes
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import requests


class ClientError(RuntimeError):
    """Per-job failure raised by worker helpers so batch runs can report partial errors."""


_PRINT_LOCK = threading.Lock()


def _log(message: str) -> None:
    with _PRINT_LOCK:
        print(message)


def _extract_filename(content_disposition: str | None) -> str | None:
    if not content_disposition:
        return None

    # Supports: attachment; filename="example.png"
    match = re.search(r'filename="?([^";]+)"?', content_disposition)
    if match:
        return match.group(1)
    return None


def _format_http_error(response: requests.Response, context: str) -> str:
    """Format the server's own error detail instead of a bare HTTP status line."""
    try:
        detail = response.json().get("detail", response.text)
    except ValueError:
        detail = response.text
    hints = {404: " (the result has expired)", 410: " (the output was already downloaded)"}
    hint = hints.get(response.status_code, "") if context == "Job" else ""
    return f"{context} failed with HTTP {response.status_code}{hint}: {detail}"


def _fail(response: requests.Response, context: str) -> None:
    """Exit with the server's own error detail instead of a bare HTTP status line."""
    sys.exit(_format_http_error(response, context))


# Answers from the proxy while the web container is cold or restarting, not job outcomes.
TRANSIENT_STATUSES = {502, 503, 504}


def _default_output_path(input_path: Path, response: requests.Response) -> Path:
    header_name = _extract_filename(response.headers.get("content-disposition"))
    if header_name:
        return input_path.with_name(Path(header_name).name)

    content_type = response.headers.get("content-type", "").lower()
    if "matroska" in content_type:
        extension = ".mkv"
    else:
        extension = ".mp4" if "video" in content_type else ".png"
    return input_path.with_name(f"{input_path.stem}_upscaled{extension}")


def _auth_headers() -> dict[str, str]:
    """Proxy-auth token pair, created with `modal workspace proxy-tokens create`."""
    key = os.getenv("MODAL_KEY")
    secret = os.getenv("MODAL_SECRET")
    if not key or not secret:
        sys.exit("Set MODAL_KEY and MODAL_SECRET to a Modal proxy auth token pair.")
    return {"Modal-Key": key, "Modal-Secret": secret}


_FLOAT_TIME_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?$")
_INT_TIME_RE = re.compile(r"^[0-9]+$")
_VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"}
_IMAGE_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".gif", ".avif", ".heic", ".heif",
}


def _parse_timestamp(value: str, label: str) -> float:
    """Parse a non-negative seconds or MM:SS(.ms) / HH:MM:SS(.ms) timestamp."""
    if not value or value != value.strip():
        raise ValueError(f"--clip {label} must not be empty or contain whitespace: {value!r}")
    parts = value.split(":")
    if len(parts) == 1:
        if not _FLOAT_TIME_RE.match(parts[0]):
            raise ValueError(f"Invalid --clip {label} timestamp: {value!r}")
        seconds = float(parts[0])
    elif len(parts) == 2:
        mins_str, secs_str = parts
        if not _INT_TIME_RE.match(mins_str) or not _FLOAT_TIME_RE.match(secs_str):
            raise ValueError(f"Invalid --clip {label} timestamp: {value!r}")
        secs = float(secs_str)
        if secs >= 60.0:
            raise ValueError(f"Invalid --clip {label} timestamp: {value!r}")
        seconds = int(mins_str) * 60 + secs
    elif len(parts) == 3:
        hours_str, mins_str, secs_str = parts
        if (
            not _INT_TIME_RE.match(hours_str)
            or not _INT_TIME_RE.match(mins_str)
            or not _FLOAT_TIME_RE.match(secs_str)
        ):
            raise ValueError(f"Invalid --clip {label} timestamp: {value!r}")
        mins = int(mins_str)
        secs = float(secs_str)
        if mins >= 60 or secs >= 60.0:
            raise ValueError(f"Invalid --clip {label} timestamp: {value!r}")
        seconds = int(hours_str) * 3600 + mins * 60 + secs
    else:
        raise ValueError(f"Invalid --clip {label} timestamp: {value!r}")

    if not math.isfinite(seconds):
        raise ValueError(f"Invalid --clip {label} timestamp: {value!r}")
    return seconds


def _parse_clip_spec(spec: str) -> tuple[str, str]:
    """Validate and split START+DURATION for --clip."""
    parts = spec.split("+")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError(
            f"Invalid --clip {spec!r}; expected START+DURATION (e.g. 00:05:00+20 or 300+20)."
        )
    start, duration = parts
    _parse_timestamp(start, "start")
    if _parse_timestamp(duration, "duration") <= 0:
        raise ValueError(f"--clip duration must be positive, got {duration!r}.")
    return start, duration


def _is_image_input(input_path: Path) -> bool:
    mime_type = mimetypes.guess_type(str(input_path))[0] or ""
    return mime_type.startswith("image/") or input_path.suffix.lower() in _IMAGE_EXTENSIONS


def _is_supported_media(input_path: Path) -> bool:
    suffix = input_path.suffix.lower()
    mime_type = mimetypes.guess_type(str(input_path))[0] or ""
    return (
        suffix in _VIDEO_EXTENSIONS
        or suffix in _IMAGE_EXTENSIONS
        or mime_type.startswith(("image/", "video/"))
    )


def _is_generated_or_partial(input_path: Path) -> bool:
    return (
        input_path.suffix.lower() == ".part"
        or input_path.name.endswith(".part")
        or input_path.stem.endswith("_upscaled")
    )


def _extract_clip_or_raise(input_path: Path, clip_spec: str, temp_dir: Path) -> Path:
    """Slice a local video segment with stream copy into temp_dir."""
    start, duration = _parse_clip_spec(clip_spec)
    clip_path = temp_dir / f"{input_path.stem}_clip{input_path.suffix}"
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-ss",
        start,
        "-i",
        str(input_path),
        "-t",
        duration,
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
        str(clip_path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except FileNotFoundError as exc:
        raise ClientError("Local ffmpeg is required for --clip but was not found on PATH.") from exc
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit code {result.returncode}"
        raise ClientError(
            f"ffmpeg failed while creating clip (exit code {result.returncode}): {detail}"
        )
    return clip_path


def _extract_clip(input_path: Path, clip_spec: str, temp_dir: Path) -> Path:
    """Slice a local video segment with stream copy into temp_dir."""
    try:
        return _extract_clip_or_raise(input_path, clip_spec, temp_dir)
    except ClientError as exc:
        sys.exit(str(exc))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Upscale an image or video with the deployed RTX VSR service and save the result locally.")
    parser.add_argument("--endpoint", required=True, help="Modal endpoint URL, e.g. https://<workspace>--rtx-media-upscaler-api.modal.run")
    parser.add_argument("--input", nargs="+", help="Path(s) to local image/video files or directories")
    parser.add_argument(
        "--call-id",
        help="Resume waiting for an already submitted job instead of uploading again",
    )
    parser.add_argument(
        "--output",
        help="Optional output file path, or output directory in multi-input/directory mode. Defaults to *_upscaled.<ext>",
    )
    parser.add_argument(
        "--max-parallel",
        type=int,
        default=2,
        help="Maximum number of jobs to run in parallel for multi-input/directory batches (default: 2)",
    )
    parser.add_argument(
        "--clip",
        metavar="START+DURATION",
        help=(
            "Slice a local video segment with ffmpeg -c copy before uploading "
            "(e.g. 00:05:00+20 or 300+20). Requires local ffmpeg."
        ),
    )
    parser.add_argument("--resize-type", default="scale by multiplier", choices=["scale by multiplier", "target dimensions"])
    parser.add_argument("--scale", type=float, default=2.0)
    parser.add_argument("--width", type=int, default=1920)
    parser.add_argument("--height", type=int, default=1080)
    parser.add_argument(
        "--quality",
        default="HIGHBITRATE_ULTRA",
        choices=[
            "BICUBIC", "LOW", "MEDIUM", "HIGH", "ULTRA",
            "HIGHBITRATE_LOW", "HIGHBITRATE_MEDIUM", "HIGHBITRATE_HIGH", "HIGHBITRATE_ULTRA",
        ],
        help="Upscaling model. HIGHBITRATE_* skips artifact suppression for clean sources.",
    )
    parser.add_argument(
        "--preprocess",
        default="",
        choices=[
            "",
            "DENOISE_LOW", "DENOISE_MEDIUM", "DENOISE_HIGH", "DENOISE_ULTRA",
            "DEBLUR_LOW", "DEBLUR_MEDIUM", "DEBLUR_HIGH", "DEBLUR_ULTRA",
        ],
        help="Optional same-resolution restoration pass applied before upscaling.",
    )
    parser.add_argument(
        "--truehdr",
        nargs="?",
        const="on",
        default="",
        help=(
            "SDR->HDR10 output (video). Bare --truehdr uses the defaults "
            "(contrast=102,saturation=102,middlegray=46,maxluminance=680); or pass NVEncC "
            "--vpp-ngx-truehdr syntax, optionally with debanding=off."
        ),
    )
    parser.add_argument(
        "--master-display",
        default="",
        help='HDR10 mastering display, NVEncC/x265 syntax: "G(x,y)B(x,y)R(x,y)WP(x,y)L(max,min)".',
    )
    parser.add_argument(
        "--max-cll", default="",
        help='HDR10 "MaxCLL,MaxFALL" in nits, e.g. "680,300" (0 = unknown). '
             "Empty (default): measured per job from the output frames.",
    )
    parser.add_argument(
        "--container", default="mp4", choices=["mp4", "mkv"],
        help="Video output container. mkv copies the source's audio, subtitles and chapters "
             "as they are; mp4 (default) re-encodes audio mp4 cannot carry and drops subtitles.",
    )
    parser.add_argument(
        "--strength", type=float, default=1.0,
        help="Upscale effect strength, 0.0-1.0. Lower values blend the model's effect back.",
    )
    parser.add_argument(
        "--preprocess-strength", type=float, default=1.0,
        help="Effect strength of the --preprocess pass, 0.0-1.0.",
    )
    parser.add_argument(
        "--frame-generation", nargs="?", const="on", default="",
        help="Video only: double the frame rate with one generated frame between each "
             "pair (30 fps becomes 60). 'on' uses the HIGH model; LOW, MEDIUM or HIGH "
             "pick one. Default: off.",
    )
    parser.add_argument(
        "--no-keep-aspect-ratio",
        action="store_false",
        dest="keep_aspect_ratio",
        default=True,
        help="Stretch to exact target dimensions instead of preserving aspect ratio inside the box",
    )
    parser.add_argument("--timeout", type=int, default=6 * 3600, help="Max seconds to wait for the job to finish")
    parser.add_argument("--poll-interval", type=float, default=5.0, help="Seconds between result polls")
    return parser


def _expand_inputs(raw_inputs: list[str], parser: argparse.ArgumentParser) -> tuple[list[Path], bool]:
    """Expand explicit files and directories into an ordered, deduplicated media list."""
    has_dir = False
    expanded: list[Path] = []
    seen: set[Path] = set()

    for raw in raw_inputs:
        if not raw:
            parser.error("--input path must not be empty")
        path = Path(raw)
        if not path.exists():
            raise FileNotFoundError(f"Input file not found: {path}")
        if path.is_dir():
            has_dir = True
            entries = sorted((p for p in path.iterdir() if p.is_file()), key=lambda p: p.name)
            candidates = [
                p for p in entries if not _is_generated_or_partial(p) and _is_supported_media(p)
            ]
            if not candidates:
                parser.error(f"No supported media files found in directory: {path}")
        elif path.is_file():
            candidates = [path]
        else:
            parser.error(f"Input path is not a file or directory: {path}")

        for candidate in candidates:
            resolved = candidate.resolve()
            if resolved not in seen:
                seen.add(resolved)
                expanded.append(candidate)

    output_is_dir = has_dir or len(raw_inputs) > 1 or len(expanded) > 1
    return expanded, output_is_dir


def _parse_batch_args() -> tuple[argparse.Namespace, list[Path], bool]:
    parser = _build_parser()
    args = parser.parse_args()

    if args.max_parallel < 1:
        parser.error("--max-parallel must be at least 1")
    if not args.input and not args.call_id:
        parser.error("--input is required unless --call-id resumes an existing job")

    if args.call_id:
        if args.clip is not None:
            parser.error("--clip cannot be combined with --call-id")
        if args.input:
            if len(args.input) > 1:
                parser.error("--call-id cannot be combined with multiple --input paths")
            single_path = Path(args.input[0])
            if single_path.is_dir():
                parser.error("--call-id cannot be combined with a directory --input")
            input_paths = [single_path]
        else:
            input_paths = [Path.cwd() / "output"]
        return args, input_paths, False

    input_paths, output_is_dir = _expand_inputs(args.input, parser)
    if args.output and output_is_dir:
        out_path = Path(args.output)
        if out_path.exists() and not out_path.is_dir():
            parser.error(f"--output must be a directory for multi-input or directory runs: {out_path}")

    if args.clip is not None:
        try:
            _parse_clip_spec(args.clip)
        except ValueError as exc:
            parser.error(str(exc))
        if any(_is_image_input(p) for p in input_paths):
            parser.error("--clip applies to video inputs only")

    return args, input_paths, output_is_dir


def _parse_args() -> tuple[argparse.Namespace, Path]:
    args, input_paths, _ = _parse_batch_args()
    return args, input_paths[0]


def _submit_or_raise(
    args: argparse.Namespace,
    input_path: Path,
    endpoint: str,
    headers: dict[str, str],
    label: str = "",
) -> str:
    """Upload the input with the job's form fields and return the call_id."""
    mime_type = mimetypes.guess_type(str(input_path))[0] or "application/octet-stream"
    data = {
        "resize_type": args.resize_type,
        "scale": str(args.scale),
        "width": str(args.width),
        "height": str(args.height),
        "keep_aspect_ratio": str(args.keep_aspect_ratio).lower(),
        "quality": args.quality,
        "preprocess": args.preprocess,
        "truehdr": args.truehdr,
        "master_display": args.master_display,
        "max_cll": args.max_cll,
        "container": args.container,
        "strength": str(args.strength),
        "preprocess_strength": str(args.preprocess_strength),
        "frame_generation": args.frame_generation,
    }

    try:
        with input_path.open("rb") as f:
            files = {"file": (input_path.name, f, mime_type)}
            submit = requests.post(
                f"{endpoint}/upscale",
                data=data,
                files=files,
                headers=headers,
                timeout=args.timeout,
            )
    except requests.RequestException as exc:
        raise ClientError(f"Upload failed: {exc}") from exc

    if submit.status_code >= 400:
        detail = _format_http_error(submit, "Upload")
        submit.close()
        raise ClientError(detail)

    try:
        call_id = submit.json()["call_id"]
    finally:
        submit.close()
    _log(f"{label}Submitted job {call_id}; waiting for the GPU worker to finish...")
    _log(f"{label}(If this client stops, resume with --call-id {call_id})")
    return call_id


def _submit(args: argparse.Namespace, input_path: Path, endpoint: str, headers: dict[str, str]) -> str:
    """Upload the input with the job's form fields and return the call_id."""
    try:
        return _submit_or_raise(args, input_path, endpoint, headers)
    except ClientError as exc:
        sys.exit(str(exc))


def _poll_or_raise(
    args: argparse.Namespace,
    endpoint: str,
    headers: dict[str, str],
    call_id: str,
    label: str = "",
) -> requests.Response:
    """Wait for the job and return the first response that is not pending or transient."""
    deadline = time.monotonic() + args.timeout
    delay = args.poll_interval
    while True:
        try:
            response = requests.get(
                f"{endpoint}/result/{call_id}",
                headers=headers,
                timeout=120,
                stream=True,
            )
        except (requests.ConnectionError, requests.Timeout) as exc:
            _log(f"{label}Poll failed ({exc.__class__.__name__}); retrying.")
            response = None
        if response is not None and response.status_code not in {202, *TRANSIENT_STATUSES}:
            return response
        if response is not None:
            transient = response.status_code in TRANSIENT_STATUSES
            response.close()
        else:
            transient = True
        if time.monotonic() >= deadline:
            raise ClientError(
                f"Timed out after {args.timeout}s waiting for job {call_id}. "
                f"Resume with --call-id {call_id}."
            )
        # Back off on errors only; a plain 202 keeps the configured cadence.
        delay = min(delay * 2, 60.0) if transient else args.poll_interval
        time.sleep(delay)


def _poll(args: argparse.Namespace, endpoint: str, headers: dict[str, str], call_id: str) -> requests.Response:
    """Wait for the job and return the first response that is not pending or transient."""
    try:
        return _poll_or_raise(args, endpoint, headers, call_id)
    except ClientError as exc:
        sys.exit(str(exc))


def _reserve_output_path(
    output_path: Path,
    reserved_paths: set[Path] | None = None,
    path_lock: threading.Lock | None = None,
) -> tuple[Path, Path]:
    """Return a non-colliding (final_path, part_path) pair without overwriting reserved inputs."""
    if reserved_paths is None:
        return output_path, output_path.with_name(output_path.name + ".part")

    def _pick() -> tuple[Path, Path]:
        candidate = output_path
        suffix_num = 2
        while True:
            part_candidate = candidate.with_name(candidate.name + ".part")
            resolved_final = candidate.resolve()
            resolved_part = part_candidate.resolve()
            if resolved_final not in reserved_paths and resolved_part not in reserved_paths:
                reserved_paths.add(resolved_final)
                reserved_paths.add(resolved_part)
                return candidate, part_candidate
            candidate = output_path.with_name(
                f"{output_path.stem}_{suffix_num}{output_path.suffix}"
            )
            suffix_num += 1

    if path_lock is None:
        return _pick()
    with path_lock:
        return _pick()


def _download_or_raise(
    args: argparse.Namespace,
    input_path: Path,
    response: requests.Response,
    output_dir: Path | None = None,
    label: str = "",
    reserved_paths: set[Path] | None = None,
    path_lock: threading.Lock | None = None,
) -> Path:
    """Stream the result to the output path, renaming it into place once complete."""
    default_path = _default_output_path(input_path, response)
    if output_dir is not None:
        output_path = output_dir / default_path.name
    elif args.output:
        output_path = Path(args.output)
    else:
        output_path = default_path
    output_path, part_path = _reserve_output_path(output_path, reserved_paths, path_lock)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    # The server deletes the output once it has been served, so write to a side file and
    # only rename after the byte count matches. A truncated file never looks complete.
    written = 0
    with part_path.open("wb") as f:
        for chunk in response.iter_content(chunk_size=1024 * 1024):
            if chunk:
                f.write(chunk)
                written += len(chunk)

    # Content-Length counts encoded bytes, so it only matches an unencoded body.
    expected = response.headers.get("content-length")
    encoded = response.headers.get("content-encoding", "identity") != "identity"
    if expected is not None and not encoded and int(expected) != written:
        raise ClientError(
            f"Download truncated: got {written} of {expected} bytes, kept in {part_path}. "
            "The server has already cleaned up this job, so it must be submitted again."
        )
    part_path.replace(output_path)

    _log(f"{label}Saved upscaled output to: {output_path}")
    return output_path


def _download(args: argparse.Namespace, input_path: Path, response: requests.Response) -> None:
    """Stream the result to the output path, renaming it into place once complete."""
    try:
        _download_or_raise(args, input_path, response)
    except ClientError as exc:
        sys.exit(str(exc))


def _run_single_job(
    args: argparse.Namespace,
    input_path: Path,
    endpoint: str,
    headers: dict[str, str],
    output_dir: Path | None = None,
    label: str = "",
    reserved_paths: set[Path] | None = None,
    path_lock: threading.Lock | None = None,
) -> Path:
    if args.call_id:
        call_id = args.call_id
    elif args.clip is not None:
        with tempfile.TemporaryDirectory(prefix="rtx_vsr_clip_") as tmp_dir:
            clip_path = _extract_clip_or_raise(input_path, args.clip, Path(tmp_dir))
            call_id = _submit_or_raise(args, clip_path, endpoint, headers, label=label)
    else:
        call_id = _submit_or_raise(args, input_path, endpoint, headers, label=label)

    response = _poll_or_raise(args, endpoint, headers, call_id, label=label)
    try:
        if response.status_code >= 400:
            raise ClientError(_format_http_error(response, "Job"))
        return _download_or_raise(
            args,
            input_path,
            response,
            output_dir=output_dir,
            label=label,
            reserved_paths=reserved_paths,
            path_lock=path_lock,
        )
    finally:
        response.close()


def _run_batch(
    args: argparse.Namespace,
    input_paths: list[Path],
    endpoint: str,
    headers: dict[str, str],
    output_dir: Path | None,
) -> None:
    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)

    reserved_paths = {p.resolve() for p in input_paths}
    path_lock = threading.Lock()
    results: dict[Path, Path | str] = {}
    failures: list[tuple[Path, str]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.max_parallel) as executor:
        future_to_path = {
            executor.submit(
                _run_single_job,
                args,
                path,
                endpoint,
                headers,
                output_dir=output_dir,
                label=f"[{path.name}] ",
                reserved_paths=reserved_paths,
                path_lock=path_lock,
            ): path
            for path in input_paths
        }
        for future in concurrent.futures.as_completed(future_to_path):
            path = future_to_path[future]
            try:
                results[path] = future.result()
            except ClientError as exc:
                msg = str(exc)
                results[path] = msg
                failures.append((path, msg))
            except Exception as exc:
                msg = f"{exc.__class__.__name__}: {exc}"
                results[path] = msg
                failures.append((path, msg))

    succeeded = len(input_paths) - len(failures)
    _log(f"\nBatch summary: {succeeded}/{len(input_paths)} succeeded, {len(failures)} failed.")
    for path in input_paths:
        outcome = results[path]
        marker = f"OK: {path.name} -> {outcome}" if isinstance(outcome, Path) else f"FAILED: {path.name} -> {outcome}"
        _log(f"  {marker}")
    if failures:
        sys.exit(f"{len(failures)} of {len(input_paths)} batch job(s) failed.")


def run() -> None:
    args, input_paths, output_is_dir = _parse_batch_args()

    endpoint = args.endpoint.rstrip("/")
    headers = _auth_headers()
    output_dir = Path(args.output) if output_is_dir and args.output else None

    if len(input_paths) > 1:
        _run_batch(args, input_paths, endpoint, headers, output_dir)
        return

    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
    try:
        _run_single_job(args, input_paths[0], endpoint, headers, output_dir=output_dir)
    except ClientError as exc:
        sys.exit(str(exc))

if __name__ == "__main__":
    run()
