import json
import os
import shutil
import subprocess
from pathlib import Path

from rtx_vsr.hdr import HdrSettings, _remux_color_args


class ContainerRequestError(ValueError):
    """Raised when the requested output container cannot be written for this input."""


def _identify_matroska_source(source_path: str) -> dict:
    """`mkvmerge -J` for the source, or ContainerRequestError if mkvmerge cannot read it.

    Called before any GPU work, so an unreadable source fails the request at once and
    not after the encode.
    """
    if shutil.which("mkvmerge") is None:
        raise ContainerRequestError(
            "Container request: container=mkv needs mkvmerge, which this image does not have."
        )
    result = subprocess.run(
        ["mkvmerge", "-J", source_path], capture_output=True, text=True,
        env={**os.environ, "LC_ALL": "C.UTF-8"},
    )
    try:
        info = json.loads(result.stdout)
    except ValueError:
        info = {}
    container = info.get("container", {})
    if not (container.get("recognized") and container.get("supported")):
        detail = "; ".join(info.get("errors") or []) or "unrecognised file format"
        raise ContainerRequestError(
            "Container request: mkvmerge cannot read this source, so container=mkv cannot "
            f"copy its audio and subtitles ({detail[-300:]}). Use container=mp4."
        )
    return info


def _mkv_colour_args(hdr: HdrSettings | None, light: tuple[int, int] | None) -> list[str]:
    """mkvmerge track-header colour options for our video (track 0 of its input file).

    mkvmerge copies neither the SPS VUI nor the HDR10 SEI into the Matroska track header:
    probed 2026-11-25 (v104), a plain remux of an HDR10 output left the Colour element
    empty. A player that reads colour from the container would then see an untagged
    stream, so the header repeats what the bitstream says: bt709 for SDR; BT.2020/PQ,
    top-left chroma, the mastering display and the light levels for HDR10.
    """
    def colour(matrix: int, transfer: int, primaries: int) -> list[str]:
        return [
            "--colour-matrix-coefficients", f"0:{matrix}", "--colour-range", "0:1",
            "--colour-transfer-characteristics", f"0:{transfer}",
            "--colour-primaries", f"0:{primaries}",
        ]

    if hdr is None:
        return colour(1, 1, 1)
    # HdrSettings.primaries is G, B, R, white point in 0.00002 units (the HEVC MDCV order).
    green_x, green_y, blue_x, blue_y, red_x, red_y, white_x, white_y = (
        value / 50000 for value in hdr.primaries
    )
    max_cll, max_fall = light or (hdr.max_cll, hdr.max_fall)
    args = [
        *colour(9, 16, 9), "--chroma-siting", "0:1,1",
        "--max-luminance", f"0:{hdr.max_mastering_luminance / 10000:g}",
        "--min-luminance", f"0:{hdr.min_mastering_luminance / 10000:g}",
        "--chromaticity-coordinates",
        f"0:{red_x:g},{red_y:g},{green_x:g},{green_y:g},{blue_x:g},{blue_y:g}",
        "--white-colour-coordinates", f"0:{white_x:g},{white_y:g}",
    ]
    # 0 means "unknown" in an explicit max_cll; the header then leaves the field out.
    if max_cll > 0:
        args += ["--max-content-light", f"0:{max_cll}"]
    if max_fall > 0:
        args += ["--max-frame-light", f"0:{max_fall}"]
    return args


def _mux_matroska(video_path: Path, source_path: Path, output_path: Path,
                  hdr: HdrSettings | None, light: tuple[int, int] | None = None) -> None:
    """Write the final MKV: our video track, and everything else from the source as it is.

    `video_path` is the local mp4 intermediate that already carries the colour VUI (and
    the HDR10 SEI); only its video track is used. Audio, subtitles, chapters, attachments
    and tags come straight from the source, so nothing is re-encoded: the mp4 output must
    transcode DTS or TrueHD to AAC and drop subtitles, this one copies them.

    Timestamps: the mp4 remux lets ffmpeg shift the source to start at 0. mkvmerge keeps a
    Matroska source's own timestamps (probed: a source starting at 10 s kept its audio at
    10 s beside our video at 0) and normalises MPEG-TS itself, so Matroska sources alone
    are shifted here, by the container start time ffmpeg would have subtracted.
    """
    source = _identify_matroska_source(source_path.as_posix())
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=format_name,start_time",
         "-of", "json", source_path.as_posix()],
        capture_output=True, text=True, check=False,
    )
    try:
        source_format = json.loads(probe.stdout).get("format", {})
        start_ms = round(float(source_format.get("start_time") or 0.0) * 1000)
    except ValueError:
        source_format, start_ms = {}, 0
    shift: list[str] = []
    # A slightly negative start is codec delay (Opus pre-skip), which mkvmerge carries
    # correctly by itself, so only a positive start is removed.
    if start_ms > 0 and "matroska" in source_format.get("format_name", ""):
        for track in source.get("tracks", []):
            if track.get("type") != "video":
                shift += ["--sync", f"{track['id']}:{-start_ms}"]
        shift += ["--chapter-sync", str(-start_ms)]

    # mkvmerge reads file names in the locale's charset. The final name can hold any
    # characters the upload had, so mkvmerge writes an ASCII name and Python renames it.
    partial_path = output_path.with_name("matroska-output.part")
    command = [
        "mkvmerge", "-o", partial_path.as_posix(),
        "--no-audio", "--no-subtitles", "--no-chapters", "--no-attachments",
        "--no-global-tags", "--no-track-tags",
        *_mkv_colour_args(hdr, light), video_path.as_posix(),
        "--no-video", *shift, source_path.as_posix(),
    ]
    result = subprocess.run(
        command, capture_output=True, text=True,
        env={**os.environ, "LC_ALL": "C.UTF-8"},
    )
    # mkvmerge exits 0, or 1 for warnings (the file is complete). Anything else is a
    # failure, including the negative status of a run killed by a signal, which can
    # leave a file with valid headers and a truncated body.
    if result.returncode not in (0, 1) or not partial_path.exists():
        partial_path.unlink(missing_ok=True)
        detail = (result.stdout.strip() or result.stderr.strip())[-1500:]
        raise RuntimeError(f"Matroska muxing failed (exit {result.returncode}): {detail}")
    if result.returncode == 1:
        warnings = [line for line in result.stdout.splitlines() if "arning" in line]
        print(f"WARNING: mkvmerge reported: {' | '.join(warnings)[-1000:]}")

    # mkvmerge skips a track it has no reader for without an error (v74 did that to mp4
    # timed text), so count what arrived against what ffprobe sees in the source.
    def stream_counts(path: Path) -> dict[str, int]:
        # JSON, top-level streams only: for MPEG-TS the flat formats list every stream a
        # second time under its program.
        probed = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "json",
             path.as_posix()], capture_output=True, text=True, check=False,
        ).stdout
        try:
            kinds = [stream.get("codec_type") for stream in json.loads(probed).get("streams", [])]
        except ValueError:
            kinds = []
        return {kind: kinds.count(kind) for kind in ("audio", "subtitle")}

    wanted, written = stream_counts(source_path), stream_counts(partial_path)
    if written != wanted:
        print(
            f"WARNING: the Matroska output has {written['audio']} audio and "
            f"{written['subtitle']} subtitle tracks, the source has {wanted['audio']} and "
            f"{wanted['subtitle']}; mkvmerge could not copy the rest."
        )
    os.replace(partial_path, output_path)


def _remux_output(video_inputs: list[str], source_path: Path, output_path: Path,
                  hdr: HdrSettings | None, container: str, light: tuple[int, int] | None,
                  scratch_dir: Path) -> None:
    """The final `-c:v copy` remux of the GPU paths: colour VUI plus the source's audio.

    `video_inputs` are the ffmpeg input arguments for the encoded video (one mp4, or the
    concat list of the segments). For mp4 the command is the one each path always ran.
    For mkv the same remux writes a video-only local intermediate (mkvmerge cannot edit
    the VUI), and _mux_matroska builds the output from it and the source.
    """
    remux = [
        "ffmpeg", "-y", "-loglevel", "error", *video_inputs,
    ]
    if container == "mkv":
        target = scratch_dir / "matroska-video.mp4"
        remux += ["-map", "0:v:0", "-an", "-c:v", "copy", *_remux_color_args(hdr),
                  target.as_posix()]
    else:
        target = output_path
        remux += [
            "-i", source_path.as_posix(),
            "-map", "0:v:0", *_audio_args(source_path.as_posix()),
            "-c:v", "copy", *_remux_color_args(hdr),
            "-movflags", "+faststart", output_path.as_posix(),
        ]
    result = subprocess.run(remux, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"Muxing failed: {result.stderr.strip()[-1500:]}")
    if container == "mkv":
        _mux_matroska(target, source_path, output_path, hdr, light)
        target.unlink(missing_ok=True)


# Audio codecs the mp4 muxer accepts as-is. Anything else (DTS, TrueHD, PCM, Vorbis, ...)
# is re-encoded to AAC, per track, with a warning.
MP4_AUDIO_COPY_CODECS = frozenset({"aac", "ac3", "eac3", "opus", "alac", "mp3", "flac"})


def _audio_args(source_path: str, input_index: int = 1) -> list[str]:
    """Map every audio track of input `input_index` into the output, copying when possible.

    Output contract (changed 2026-10-03): all audio tracks are kept, and each one is
    stream-copied unless mp4 cannot carry its codec, in which case only that track is
    re-encoded to AAC 192k. Before, only the first track was kept.
    """
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "a",
            "-show_entries", "stream=codec_name", "-of", "csv=p=0", source_path,
        ],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        print(
            "WARNING: could not probe audio codecs "
            f"({result.stderr.strip()[:300]}); re-encoding all audio tracks to AAC."
        )
        return ["-map", f"{input_index}:a?", "-c:a", "aac", "-b:a", "192k"]
    codecs = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not codecs:
        return []
    args = ["-map", f"{input_index}:a"]
    reencoded = []
    for index, codec in enumerate(codecs):
        if codec in MP4_AUDIO_COPY_CODECS:
            args += [f"-c:a:{index}", "copy"]
        else:
            args += [f"-c:a:{index}", "aac", f"-b:a:{index}", "192k"]
            reencoded.append(f"#{index} {codec}")
    if reencoded:
        print(
            "WARNING: mp4 cannot carry these audio tracks as-is, re-encoding them to AAC "
            f"192k: {', '.join(reencoded)}."
        )
    return args
