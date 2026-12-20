import contextlib
import dataclasses
import queue
import re
import subprocess
import threading
from fractions import Fraction
from pathlib import Path

from rtx_vsr.config import (
    NVENC_AQ_STRENGTH,
    NVENC_BFRAMES,
    NVENC_CQ,
    NVENC_CREATE_ATTEMPTS,
    NVENC_LEVEL,
    NVENC_MAX_MBPS,
    NVENC_MULTIPASS,
    NVENC_PRESET,
    NVENC_REFS,
    NVENC_SFE,
    NVENC_TUNING,
    SEGMENT_SECONDS,
    SEGMENTED_MIN_SECONDS,
)
from rtx_vsr.containers import _audio_args


def _encoder_works(encoder: str, extra_args: tuple[str, ...] = ()) -> bool:
    """One-frame probe of an encoder, optionally with the extra options we want to use."""
    result = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=black:s=256x256:d=0.1",
            "-frames:v", "1", "-c:v", encoder, *extra_args, "-f", "null", "-",
        ],
        capture_output=True,
        check=False,
    )
    return result.returncode == 0


# Quality options shared by both NVENC encoders. These mirror the settings the reference
# NVEncC pipeline uses: VBR with a quality target, full-resolution two-pass, spatial and
# temporal AQ, a deep lookahead, and B-frames with a middle B-reference. 9th-gen NVENC
# (RTX PRO 6000, Video Codec SDK 13.0 / driver 570+) supports all of them; an encoder that
# does not will fail loudly through the ffmpeg stderr tail rather than degrade silently.
NVENC_QUALITY_ARGS = [
    "-preset", NVENC_PRESET,
    "-rc", "vbr", "-cq", NVENC_CQ, "-b:v", "0",
    # Same ceiling as the GPU path; without -maxrate ffmpeg leaves maxBitRate at 0 too.
    *(["-maxrate", f"{NVENC_MAX_MBPS}M", "-bufsize", f"{NVENC_MAX_MBPS}M"]
      if NVENC_MAX_MBPS > 0 else []),
    "-multipass", NVENC_MULTIPASS,
    "-spatial-aq", "1", "-temporal-aq", "1", "-aq-strength", NVENC_AQ_STRENGTH,
    "-rc-lookahead", "32",
    "-bf", NVENC_BFRAMES, "-b_ref_mode", "middle",
]


# HEVC MaxLumaSr (luma samples per second) of the level 5.x family, Table A.9.
_HEVC_LEVEL_LUMA_RATE = {"5": 267_386_880, "5.0": 267_386_880, "5.1": 534_773_760,
                         "5.2": 1_069_547_520}


def _hevc_level(width: int, height: int, fps: float | None = None) -> str | None:
    """NVENC_LEVEL for outputs that fit level 5.x (up to 4096x2176), else None.

    Above 4K the driver picks the level (it chose 6.0 or 6.2 at 8K; with the ceiling
    restored that no longer changes the file size). With the VBV buffer at 1.6x the
    ceiling, a session at a different resolution than the previous job in the same warm
    container failed nvEncInitializeEncoder with error 8 (4K->8K and 8K->4K); a 1 s buffer
    fixed it for 4K, 1620p and 8K in both orders (2026-10-03).

    `fps` is given only for frame-generated output, whose doubled rate can pass the
    configured level's sample rate (4K above 64 fps at 5.1): the level then rises to 5.2,
    and beyond that the driver picks. Without `fps` the answer is what it always was.
    """
    if not NVENC_LEVEL or width * height > 8_912_896:  # level 5.x MaxLumaPs
        return None
    if fps is None:
        return NVENC_LEVEL
    if NVENC_LEVEL not in _HEVC_LEVEL_LUMA_RATE:
        return NVENC_LEVEL
    rate = width * height * fps
    for level in (NVENC_LEVEL, "5.2"):
        if rate <= _HEVC_LEVEL_LUMA_RATE[level]:
            return level
    return None


def _frame_clock(fps: float, multiplier: int = 1) -> tuple[int, int, int, int]:
    """(fps numerator, fps denominator, muxer time-base denominator, ticks per frame).

    Without frame generation this is the clock both GPU paths always used: a 90 kHz time
    base and the rounded tick count. A multiplied rate gets an exact clock instead, since
    rounding is no longer harmless there: 59.94 fps is 1501.5 ticks of 90 kHz, and 1502
    would run the picture 1.2 s late per hour against the source's audio.
    """
    fps_num, fps_den = Fraction(fps).limit_denominator(65535).as_integer_ratio()
    if multiplier == 1:
        return fps_num, fps_den, 90000, round(90000 * fps_den / fps_num)
    fps_num *= multiplier
    scale = -(-10000 // fps_num)  # keep the time base at 10 kHz or finer
    return fps_num, fps_den, fps_num * scale, fps_den * scale


def _ffmpeg_encode_command(
    encoder: str,
    output_width: int,
    output_height: int,
    fps: float,
    audio_source_path: str | None,
    output_path: str,
    tune: str | None = None,
    refs: bool = False,
) -> list[str]:
    tune_args = ["-tune", tune] if tune else []
    refs_args = ["-refs", NVENC_REFS] if refs else []
    # Split-Frame Encoding is HEVC/AV1 only, so it is not added for h264_nvenc.
    sfe_args = ["-split_encode_mode", NVENC_SFE] if NVENC_SFE else []
    if encoder == "hevc_nvenc":
        # 10-bit Main 10 even from 8-bit sources: the extra encode precision costs nothing
        # on NVENC and keeps VSR's smooth gradients from banding.
        level = _hevc_level(output_width, output_height)
        codec_args = [
            "-c:v", encoder, *NVENC_QUALITY_ARGS, *tune_args, *refs_args, *sfe_args,
            "-profile:v", "main10", "-tier", "high", "-pix_fmt", "p010le",
            *(["-level", level] if level else []),
        ]
    elif encoder.endswith("_nvenc"):
        codec_args = ["-c:v", encoder, *NVENC_QUALITY_ARGS, *tune_args, *refs_args,
                      "-pix_fmt", "yuv420p"]
    else:
        codec_args = ["-c:v", "libx264", "-preset", "medium", "-crf", "18",
                      "-pix_fmt", "yuv420p"]
    # Rational fps avoids float drift for NTSC rates like 29.97/23.976.
    fps_str = str(Fraction(fps).limit_denominator(1001))
    return [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{output_width}x{output_height}", "-r", fps_str,
        "-i", "pipe:0",
        # No audio source: the output is the video-only intermediate of an mkv job.
        *(["-i", audio_source_path] if audio_source_path else []),
        "-map", "0:v:0",
        # Raw RGB carries no color metadata, so swscale would convert with its bt601
        # default while players read HD output as bt709 — a visible hue shift. Convert
        # with bt709 explicitly, then setparams tags primaries and transfer as well:
        # the -colorspace/-color_primaries output options alone left both "unknown" in
        # the encoded stream, since NVENC writes its VUI from the frame properties.
        "-vf", "scale=out_color_matrix=bt709:out_range=tv,"
               "setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv",
        "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
        *codec_args,
        *(_audio_args(audio_source_path) if audio_source_path else ["-an"]),
        # No -shortest: it cut the picture to the audio's length (347 of 352 frames on a
        # clip whose audio ended 80 ms early, probed 2026-11-25). The GPU paths never had it.
        "-movflags", "+faststart",
        output_path,
    ]


def _put_until_stopped(target: queue.Queue, item, stop: threading.Event) -> bool:
    """Put into a bounded queue, giving up once `stop` is set.

    A plain put() blocks forever when the consumer has died mid-job: the reader thread
    then stays alive in the warm container, pinning the NVDEC session and its queued
    CUDA frames until the container scales down.
    """
    while not stop.is_set():
        try:
            target.put(item, timeout=0.5)
            return True
        except queue.Full:
            continue
    return False


def _stop_reader(reader, frame_queue: queue.Queue, stop: threading.Event) -> None:
    """Release a reader thread after the consumer stops, whether it finished or raised."""
    stop.set()
    with contextlib.suppress(queue.Empty):
        while True:
            frame_queue.get_nowait()
    if reader is not None:
        reader.join(timeout=10)
        if reader.is_alive():
            print("WARNING: video reader thread did not exit within 10s of the job ending.")


def _probe_video_metadata(input_path: str) -> tuple[int, int, float]:
    """Read width/height/fps with ffprobe; the decoder is ffmpeg, so ask ffmpeg."""
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height,r_frame_rate,avg_frame_rate",
            "-of", "default=noprint_wrappers=1:nokey=0", input_path,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise ValueError(f"Failed to probe uploaded video: {result.stderr.strip()[:500]}")

    fields = {}
    for line in result.stdout.splitlines():
        key, _, value = line.partition("=")
        fields[key.strip()] = value.strip()

    try:
        width = int(fields["width"])
        height = int(fields["height"])
    except (KeyError, ValueError) as exc:
        raise ValueError("Uploaded video has no decodable video stream.") from exc

    fps = 0.0
    for key in ("avg_frame_rate", "r_frame_rate"):
        raw = fields.get(key, "")
        if "/" in raw:
            num, _, den = raw.partition("/")
            with contextlib.suppress(ValueError, ZeroDivisionError):
                fps = int(num) / int(den)
        if fps > 0:
            break
    if fps <= 0:
        fps = 30.0
    return width, height, fps


# ffprobe colour_space values -> swscale in_color_matrix names.
_SWS_MATRIX = {
    "bt709": "bt709", "smpte170m": "smpte170m", "bt470bg": "bt470",
    "smpte240m": "smpte240m", "fcc": "fcc", "bt2020nc": "bt2020", "bt2020c": "bt2020",
}
INTERLACED_FIELD_ORDERS = frozenset({"tt", "bb", "tb", "bt"})


def _probe_decode_hints(input_path: str) -> dict[str, str]:
    """field_order, colour tags, pix_fmt and height of the first video stream."""
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries",
            "stream=field_order,color_space,color_range,color_transfer,pix_fmt,height",
            "-of", "default=noprint_wrappers=1", input_path,
        ],
        capture_output=True, text=True, check=False,
    )
    hints = {}
    for line in result.stdout.splitlines():
        key, _, value = line.partition("=")
        hints[key.strip()] = value.strip()
    return hints


HDR_TRANSFERS = frozenset({"smpte2084", "arib-std-b67"})


def _is_hdr_source(hints: dict[str, str]) -> bool:
    """PQ or HLG transfer: already HDR, so TrueHDR (an SDR->HDR model) must not run."""
    return hints.get("color_transfer", "") in HDR_TRANSFERS


def _is_ten_bit_sdr(hints: dict[str, str]) -> bool:
    """An SDR source with 10 or more bits per sample (yuv420p10le, p010le, ...).

    Those decode as x2bgr10le and run VSR in RGB10A2, so the extra bits reach VSR instead
    of being rounded to 8 at decode. HDR sources stay on the planar VSR path.
    """
    pix_fmt = hints.get("pix_fmt", "")
    # Planar/semi-planar 9-16 bit (yuv420p10le, p010le, ...) and packed 16-bit RGB (rgb48le,
    # bgr48be, rgba64le, ...).
    deep = re.search(r"p0(1[0-6])|(?:9|1[0-6]|48|64)(?:le|be)$", pix_fmt) is not None
    return deep and not _is_hdr_source(hints)


def _ffmpeg_decode_command(
    input_path: str,
    use_nvdec: bool,
    segment: "VideoSegment | None" = None,
    pts_log: str | None = None,
    pix_fmt: str = "rgb24",
    lookahead: bool = False,
) -> list[str]:
    """rawvideo rgb24 decode of the whole input, or of one segment of it.

    `pix_fmt="x2bgr10le"` keeps 10-bit sources at 10 bits: one little-endian word per
    pixel, R in bits 0-9, G 10-19, B 20-29, alpha 3 -- exactly nvvfx's RGB10A2 layout.

    A segment seeks to the keyframe at or before its start (input -ss, which is relative
    to the container's start_time -- with an absolute time MPEG-TS lost 254 of 1526
    frames), keeps original timestamps (-copyts) and cuts [start_pts, end_pts) with trim,
    in the stream's own time base. Seeking 1 s early costs one GOP of decode and makes a
    demuxer that lands late impossible to miss: `pts_log` records the source pts of every
    delivered frame, and _SegmentDecoder.finish() checks the first one is exactly the
    segment's start. Verified frame-exact (framemd5 against a full decode) on mkv, mp4,
    ts and m2ts, interlace-flagged H.264 and progressive H.264.

    `lookahead` also delivers the frame at end_pts, the next segment's first frame:
    frame generation needs it to fill the gap between this segment's last frame and it.
    """
    hwaccel = ["-hwaccel", "cuda"] if use_nvdec else []
    seek: list[str] = []
    stream_map: list[str] = []
    trim = ""
    if segment is not None:
        # The keyframe scan reads v:0, so the decode must too (ffmpeg's default pick is the
        # largest video stream, which can be an attached cover image).
        stream_map = ["-map", "0:v:0"]
        seek = ["-copyts"]
        if segment.start_pts is not None:
            start_seconds = float(segment.start_pts * segment.time_base) - segment.start_time
            seek_seconds = max(0.0, start_seconds - 1.0)
            seek += ["-noaccurate_seek", "-ss", f"{seek_seconds:.6f}"]
        bounds = [f"start_pts={segment.start_pts}"] if segment.start_pts is not None else []
        if segment.end_pts is not None:
            # trim drops frames at or after end_pts, so one tick more keeps that frame.
            bounds += [f"end_pts={segment.end_pts + (1 if lookahead else 0)}"]
        trim = f"trim={':'.join(bounds)}," if bounds else ""
    stats: list[str] = []
    if pts_log is not None:
        # The rawvideo encoder's own time base is 1/fps; demux keeps the source pts exact.
        stats = ["-enc_time_base:v", "demux", "-stats_enc_pre", pts_log,
                 "-stats_enc_pre_fmt", "{pts}"]
    # Untagged streams are the norm on Blu-ray and broadcast HD, and swscale treats an
    # unspecified matrix as BT.601 -- a visible hue shift on HD, since the encode side
    # tags the output bt709. Pick the matrix the way NVDEC's own RGB path does: the
    # stream's tag if present, else BT.709 above 576 lines and BT.601 at or below.
    hints = _probe_decode_hints(input_path)
    matrix = _SWS_MATRIX.get(hints.get("color_space", ""))
    if matrix is None:
        height = int(hints["height"]) if hints.get("height", "").isdigit() else 1080
        matrix = "bt709" if height > 576 else "smpte170m"
    in_range = "pc" if hints.get("color_range") == "pc" else "tv"
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "error", *hwaccel, *seek,
        "-i", input_path, *stream_map, "-an", "-sn", "-dn",
        # rawvideo output defaults to CFR, which duplicates frames to fill timestamp gaps
        # (measured 306 frames from a 304-frame Blu-ray cut). Pass frames through 1:1.
        "-fps_mode", "passthrough",
        # Both flags are load-bearing. Without full_chroma_int swscale converts through
        # integer lookup tables that sit ~1.6 Y levels low (measured -1.64 on real content
        # and on a neutral grey ramp; exact with the flags: +0.004). accurate_rnd alone
        # does not leave the table path, and NVDEC hands over nv12, where
        # full_chroma_int alone is enough but yuv420p (CPU decode) needs both.
        "-vf", f"{trim}scale=in_color_matrix={matrix}:in_range={in_range}"
               ":flags=bicubic+accurate_rnd+full_chroma_int",
        *stats,
        "-f", "rawvideo", "-pix_fmt", pix_fmt, "pipe:1",
    ]


def _nvdec_can_decode(input_path: str) -> bool:
    """NVDEC has no engine for some codecs (e.g. 10-bit H.264); probe one frame first."""
    result = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-hwaccel", "cuda",
            "-i", input_path, "-frames:v", "1", "-f", "null", "-",
        ],
        capture_output=True,
        check=False,
    )
    return result.returncode == 0


@dataclasses.dataclass(frozen=True)
class VideoSegment:
    """[start_pts, end_pts) of the first video stream, in its time base.

    None means unbounded: the first segment has no lower bound and the last none upper,
    so the segments together yield exactly what a full decode does, including any frames
    shown before the first keyframe.
    """

    index: int
    start_pts: int | None
    end_pts: int | None
    time_base: Fraction
    start_time: float


def _plan_segments(input_path: str, sessions: int) -> list[VideoSegment] | None:
    """Cut points at source keyframes for the parallel encoder, or None to stay unsegmented.

    Aims for a multiple of `sessions` segments of at most SEGMENT_SECONDS each, every cut
    snapped to the keyframe nearest its ideal position, so static assignment (segment i
    to session i mod N) gives every session about the same amount of video.
    """
    probe = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=time_base:format=start_time,duration",
            "-of", "default=noprint_wrappers=1", input_path,
        ],
        capture_output=True, text=True, check=False,
    )
    fields: dict[str, str] = {}
    for line in probe.stdout.splitlines():
        key, _, value = line.partition("=")
        fields.setdefault(key.strip(), value.strip())
    try:
        time_base = Fraction(fields["time_base"])
        duration = float(fields["duration"])
    except (KeyError, ValueError, ZeroDivisionError):
        return None
    if duration < SEGMENTED_MIN_SECONDS:
        return None
    try:
        start_time = float(fields.get("start_time", "0"))
    except ValueError:
        start_time = 0.0

    # Demux only: a packet scan of a two-hour film takes seconds.
    packets = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "packet=pts,flags", "-of", "csv=p=0", input_path,
        ],
        capture_output=True, text=True, check=False,
    ).stdout.split()
    keyframes = []
    for row in packets:
        pts, _, flags = row.partition(",")
        if "K" in flags and pts.lstrip("-").isdigit():
            keyframes.append(int(pts))
    keyframes = sorted(set(keyframes))

    def segment(index: int, start: int | None, end: int | None) -> VideoSegment:
        return VideoSegment(index, start, end, time_base, start_time)

    if len(keyframes) < 2:
        # Nowhere to cut, but still take the segmented path: it bounds the muxer's memory.
        return [segment(0, None, None)]
    count = sessions * max(1, -(-int(duration) // int(max(1.0, sessions * SEGMENT_SECONDS))))
    first, span = keyframes[0], keyframes[-1] - keyframes[0]
    cuts: list[int] = []
    for k in range(1, count):
        ideal = first + span * k / count
        nearest = min(keyframes, key=lambda pts: abs(pts - ideal))
        if nearest > first and (not cuts or nearest > cuts[-1]):
            cuts.append(nearest)
    bounds = [None, *cuts, None]
    return [segment(i, bounds[i], bounds[i + 1]) for i in range(len(bounds) - 1)]


class _SegmentDecoder:
    """One segment's piped ffmpeg decode, read on its own thread into a bounded queue.

    Started one segment ahead of use, so ffmpeg's start-up (0.5 s idle, 2-6 s with eight
    decoders launching at once on 6 cores) overlaps the previous segment's encode.
    """

    def __init__(self, input_path: str, use_nvdec: bool, segment: VideoSegment,
                 frame_bytes: int, scratch_dir: Path, pix_fmt: str = "rgb24",
                 lookahead: bool = False) -> None:
        self.segment = segment
        # True when the last delivered frame is the next segment's first (see
        # _ffmpeg_decode_command); the last segment has no such frame.
        self.lookahead = lookahead and segment.end_pts is not None
        self.frame_bytes = frame_bytes
        self.stop = threading.Event()
        self.pts_log = scratch_dir / f"segment-{segment.index:05d}.pts"
        self.log_path = scratch_dir / f"segment-{segment.index:05d}-decode.log"
        self.log_handle = open(self.log_path, "wb")
        try:
            self.proc = subprocess.Popen(
                _ffmpeg_decode_command(
                    input_path, use_nvdec, segment, self.pts_log.as_posix(), pix_fmt,
                    self.lookahead,
                ),
                stdout=subprocess.PIPE,
                stderr=self.log_handle,
            )
        except BaseException:
            self.log_handle.close()
            raise
        self.queue: queue.Queue = queue.Queue(maxsize=8)
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self) -> None:
        try:
            while True:
                buffer = self.proc.stdout.read(self.frame_bytes)
                if not buffer or len(buffer) < self.frame_bytes:
                    break
                if not _put_until_stopped(self.queue, buffer, self.stop):
                    return
        except Exception as exc:  # surfaced on the consuming thread
            _put_until_stopped(self.queue, exc, self.stop)
        finally:
            _put_until_stopped(self.queue, None, self.stop)

    def frames(self):
        while True:
            item = self.queue.get()
            if isinstance(item, Exception):
                raise RuntimeError(f"Decoding segment {self.segment.index} failed.") from item
            if item is None:
                return
            yield item

    def close(self) -> None:
        """Release the process and reader, whether the segment finished or not."""
        with contextlib.suppress(Exception):
            self.proc.stdout.close()
        if self.proc.poll() is None:
            self.proc.kill()
        _stop_reader(self.reader, self.queue, self.stop)
        self.proc.wait()
        self.log_handle.close()

    def finish(self, frame_count: int) -> None:
        """Fail loudly unless ffmpeg delivered exactly this segment's frames."""
        return_code = self.proc.wait()
        self.log_handle.close()
        tail = self.log_path.read_bytes()[-1500:].decode("utf-8", errors="replace").strip()
        if return_code != 0:
            raise RuntimeError(f"ffmpeg decode of segment {self.segment.index} failed: {tail}")
        pts = [int(value) for value in self.pts_log.read_text().split()]
        start, end = self.segment.start_pts, self.segment.end_pts
        # With lookahead the last frame is the next segment's keyframe, not ours.
        own = pts[:-1] if self.lookahead else pts
        problem = None
        if len(pts) != frame_count:
            problem = f"logged {len(pts)} frames but delivered {frame_count}"
        elif not own:
            problem = "no frames decoded"
        elif start is not None and pts[0] != start:
            # The seek landed after the segment's keyframe: frames would be lost.
            problem = f"first frame pts {pts[0]}, expected the keyframe at {start}"
        elif end is not None and max(own) >= end:
            problem = f"frame pts {max(own)} is past the segment end {end}"
        elif self.lookahead and pts[-1] != end:
            problem = f"last frame pts {pts[-1]}, expected the next segment's keyframe at {end}"
        if problem:
            raise RuntimeError(f"Segment {self.segment.index} decode is not frame-exact: {problem}. {tail}")


@dataclasses.dataclass
class _EncoderStats:
    """One accumulator per NVENC session, including packets from EndEncode."""

    qp_sum: int = 0
    samples: int = 0

    def record(self, packet: dict) -> None:
        qp = (packet.get("stats") or {}).get("frameAvgQP")
        if isinstance(qp, int) and 0 <= qp <= 51:  # HEVC, including lossless
            self.qp_sum += qp
            self.samples += 1

    @staticmethod
    def summary(sessions: list["_EncoderStats"], frames: int) -> str:
        # Unequal segment lengths require weighting by frames, not sessions.
        samples = sum(s.samples for s in sessions)
        if not samples or samples != frames:
            return f"mean QP unavailable ({samples}/{frames} frames)"
        return f"mean QP={sum(s.qp_sum for s in sessions) / samples:.2f}"


def _nvenc_encoder_kwargs() -> dict[str, str]:
    # Equivalent to NVEncC `--qvbr <cq> --preset p5 --tune uhq --tier high --level 5.1
    # --max-bitrate 100000 --multipass 2pass-full --aq --aq-strength N --aq-temporal
    # --bframes 5 --lookahead 32`. Main 10 needs no kwarg: the profile autoselects
    # from the P010 input surface. Reference lists are left to the driver (NVEncC's
    # `MultiRef L0:auto L1:auto`); numrefl0/1 forced 5+5 and measured no faster.
    #
    # Two spellings here are load-bearing and were wrong before. PyNvVideoCodec's
    # option parser drops unknown keys silently (they land in a map<string,string>
    # with no validation), so a typo costs quality with no error:
    #   * `qp` is not a key at all. The old `qp="19"` did nothing and this path ran
    #     plain VBR at the default ~10 Mbps target -- the 2x bitrate gap against the
    #     piped path. The quality-target key is `cq` (NVENC targetQuality).
    #   * the tuning value is `uhq`, not `ultra_high_quality`, and HQ is
    #     `high_quality`, not `hq`; anything else falls through to UNDEFINED, which
    #     surfaces as error 8 at CreateEncoder.
    #   * `temporalaq` enables on any non-empty string (even "0"); "" left it unset.
    # `aq` is a single key that both enables AQ and sets its strength.
    return dict(
        codec="hevc", preset=NVENC_PRESET.upper(),
        tuning_info={"hq": "high_quality"}.get(NVENC_TUNING, NVENC_TUNING),
        rc="vbr", cq=NVENC_CQ, multipass=NVENC_MULTIPASS, tier="high",
        aq=NVENC_AQ_STRENGTH, temporalaq="1", lookahead="32",
        bf=NVENC_BFRAMES, gop="250",
    )


def _create_hevc_encoders(count: int, width: int, height: int,
                          fps: float | None = None) -> list:
    """Up to `count` identically configured NVENC sessions, ceiling restored, same SPS.

    Every session of one job must emit byte-identical parameter sets: FFmpegMuxer strips
    the inline VPS/SPS/PPS from IDR packets (the hvcC box carries them), and the joined
    file has one hvcC, so a segment encoded under different parameters would be decoded
    against the wrong ones. Probed 2026-10-04: at the explicit level all sessions match.
    Returns fewer sessions (with a WARNING) only if a no-level fallback cannot match.

    `fps` is the output rate of a frame-generated job. Without it the session assumes
    30 fps, as it always has; at 60 fps the bitrate ceiling would then allow twice the
    bits per second. Probed 2026-12-20: `fps="60"` sets frameRateNum and changes only the
    SPS timing fields.
    """
    import PyNvVideoCodec as nvc

    kwargs = _nvenc_encoder_kwargs()
    if fps is not None:
        kwargs["fps"] = str(round(fps))

    def create(level: str | None):
        for attempt in range(1, NVENC_CREATE_ATTEMPTS + 1):
            try:
                encoder = nvc.CreateEncoder(
                    width, height, "P010", False, **kwargs, **({"level": level} if level else {}),
                )
                break
            except Exception as exc:  # noqa: BLE001 - PyNvVCException is not importable by name
                if "error 8" not in str(exc) or attempt == NVENC_CREATE_ATTEMPTS:
                    raise
                print(f"NVENC CreateEncoder returned error 8 (intermittent), attempt {attempt} "
                      f"of {NVENC_CREATE_ATTEMPTS}; retrying.")
        # `cq` makes PyNvVideoCodec zero maxBitRate, and the driver then caps VBR at its
        # own default (~32 Mbps at 5.1), so CQ never reached its target. Restore the
        # ceiling before the first frame -- and before GetSequenceParams(), since the
        # HRD values land in the VPS/SPS the muxer stores as extradata.
        if NVENC_MAX_MBPS > 0:
            rc = encoder.GetEncodeReconfigureParams()
            rc.maxBitRate = NVENC_MAX_MBPS * 1_000_000
            rc.vbvBufferSize = NVENC_MAX_MBPS * 1_000_000
            if not encoder.Reconfigure(rc):
                raise RuntimeError("NVENC Reconfigure() refused the bitrate ceiling.")
        return encoder

    level = _hevc_level(width, height, fps)
    try:
        encoders = [create(level) for _ in range(count)]
    except Exception as exc:  # noqa: BLE001
        if not level or "error 8" not in str(exc):
            raise
        # An explicit level at P5+fullres is rejected (error 8) at random; six straight
        # rejections have not been observed. Fall back loudly rather than fail the job.
        print(
            f"WARNING: NVENC rejected explicit HEVC level {level} (error 8) "
            f"{NVENC_CREATE_ATTEMPTS} times in a row; using the driver-selected level. "
            "The ceiling still applies, but the stream may carry a different level_idc."
        )
        level = None
        encoders = [create(None) for _ in range(count)]

    reference = bytes(encoders[0].GetSequenceParams())
    matched = [encoders[0]]
    for encoder in encoders[1:]:
        for attempt in range(1, NVENC_CREATE_ATTEMPTS + 1):
            if bytes(encoder.GetSequenceParams()) == reference:
                matched.append(encoder)
                break
            # Without an explicit level the driver picks one per session (5.0 or 6.0
            # for the same input), so a session can disagree with the first.
            if attempt < NVENC_CREATE_ATTEMPTS:
                encoder = create(level)
    if len(matched) < count:
        print(
            f"WARNING: only {len(matched)} of {count} NVENC sessions produced matching "
            "parameter sets; encoding with fewer sessions (slower, same output format)."
        )
    return matched
