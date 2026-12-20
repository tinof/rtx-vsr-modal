from fractions import Fraction

import pytest

from rtx_vsr import codecs
from rtx_vsr.codecs import VideoSegment, _frame_clock, _hevc_level, _SegmentDecoder
from rtx_vsr.config import _normalize_frame_generation
from rtx_vsr.frame_generation import _FrameGenerator


def _generator() -> _FrameGenerator:
    return _FrameGenerator(lambda previous, current: f"{previous}+{current}", str.lower)


def test_stream_is_doubled_and_the_last_frame_is_shown_twice():
    generator = _generator()
    out = []
    for frame in ("A", "B", "C"):
        out += generator.push(frame)
    out += generator.finish()
    assert out == ["a", "a+b", "b", "b+c", "c", "c"]
    assert generator.finish() == []


def test_a_segment_drops_its_lookahead_frame_after_generating_towards_it():
    generator = _generator()
    out = []
    for frame in ("A", "B", "NEXT"):  # NEXT is the following segment's first frame
        out += generator.push(frame)
    generator.drop_lookahead()
    assert out == ["a", "a+b", "b", "b+next"]
    # The next segment on this worker starts clean: no frame generated across the gap.
    assert generator.push("X") == []


def test_a_single_frame_is_shown_twice():
    generator = _generator()
    assert generator.push("A") == []
    assert generator.finish() == ["a", "a"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("", None), (None, None), ("off", None), ("on", "HIGH"), ("2x", "HIGH"),
     (" medium ", "MEDIUM"), ("LOW", "LOW"), ("High", "HIGH")],
)
def test_normalize_frame_generation(raw, expected):
    assert _normalize_frame_generation(raw) == expected


def test_normalize_frame_generation_rejects_unknown_models():
    with pytest.raises(ValueError, match="Unsupported frame_generation"):
        _normalize_frame_generation("ultra")


@pytest.mark.parametrize(
    ("width", "height", "fps", "expected"),
    [
        (3840, 2160, None, "5.1"),  # unchanged without a frame rate
        (3840, 2160, 60.0, "5.1"),
        (3840, 2160, 59.94, "5.1"),
        (4096, 2176, 60.0, "5.1"),  # exactly MaxLumaSr of 5.1
        (3840, 2160, 100.0, "5.2"),
        (3840, 2160, 120.0, "5.2"),
        (3840, 2160, 240.0, None),
        (7680, 4320, 60.0, None),
    ],
)
def test_hevc_level_rises_with_the_output_frame_rate(monkeypatch, width, height, fps, expected):
    monkeypatch.setattr(codecs, "NVENC_LEVEL", "5.1")
    assert _hevc_level(width, height, fps) == expected


def test_hevc_level_keeps_a_level_outside_the_5x_table(monkeypatch):
    monkeypatch.setattr(codecs, "NVENC_LEVEL", "6.0")
    assert _hevc_level(3840, 2160, 120.0) == "6.0"


@pytest.mark.parametrize("fps", [23.976023976, 25.0, 29.97002997, 30.0, 50.0, 59.94005994])
def test_frame_clock_is_the_old_90khz_clock_without_frame_generation(fps):
    fps_num, fps_den, time_base, increment = _frame_clock(fps)
    assert time_base == 90000
    assert increment == round(90000 * fps_den / fps_num)
    assert Fraction(fps_num, fps_den) == Fraction(fps).limit_denominator(65535)


@pytest.mark.parametrize(
    ("fps", "rate"),
    [(30.0, Fraction(60)), (25.0, Fraction(50)), (29.97002997, Fraction(60000, 1001)),
     (23.976023976, Fraction(48000, 1001))],
)
def test_frame_clock_is_exact_for_a_doubled_rate(fps, rate):
    fps_num, fps_den, time_base, increment = _frame_clock(fps, 2)
    assert Fraction(fps_num, fps_den) == rate
    assert Fraction(time_base, increment) == rate  # ticks per frame divide the time base exactly
    assert time_base >= 10000


def test_decode_command_keeps_the_next_keyframe_only_with_lookahead(monkeypatch):
    monkeypatch.setattr(codecs, "_probe_decode_hints", lambda path: {})
    segment = VideoSegment(1, 3000, 6000, Fraction(1, 1000), 0.0)

    def trim(lookahead: bool) -> str:
        command = codecs._ffmpeg_decode_command("in.mkv", True, segment, lookahead=lookahead)
        return command[command.index("-vf") + 1].split(",")[0]

    assert trim(False) == "trim=start_pts=3000:end_pts=6000"
    assert trim(True) == "trim=start_pts=3000:end_pts=6001"


class _Process:
    def wait(self) -> int:
        return 0


class _Handle:
    def close(self) -> None:
        pass


def _finished_decoder(tmp_path, pts, lookahead, end_pts=6000) -> _SegmentDecoder:
    decoder = _SegmentDecoder.__new__(_SegmentDecoder)
    decoder.segment = VideoSegment(1, 3000, end_pts, Fraction(1, 1000), 0.0)
    decoder.lookahead = lookahead and end_pts is not None
    decoder.proc, decoder.log_handle = _Process(), _Handle()
    decoder.pts_log = tmp_path / "segment.pts"
    decoder.pts_log.write_text("\n".join(str(value) for value in pts))
    decoder.log_path = tmp_path / "decode.log"
    decoder.log_path.write_bytes(b"")
    return decoder


def test_segment_finish_accepts_the_lookahead_frame_at_the_segment_end(tmp_path):
    _finished_decoder(tmp_path, [3000, 4000, 5000, 6000], lookahead=True).finish(4)


@pytest.mark.parametrize(
    ("pts", "lookahead", "message"),
    [
        ([3000, 4000, 5000, 6000], False, "past the segment end"),
        ([3000, 4000, 5000], True, "expected the next segment's keyframe"),
        ([3000, 4000, 6000, 7000], True, "past the segment end"),
        ([6000], True, "no frames decoded"),
        ([4000, 5000, 6000], True, "expected the keyframe at 3000"),
    ],
)
def test_segment_finish_rejects_a_decode_that_is_not_frame_exact(tmp_path, pts, lookahead, message):
    with pytest.raises(RuntimeError, match=message):
        _finished_decoder(tmp_path, pts, lookahead).finish(len(pts))


def test_the_last_segment_has_no_lookahead_frame(tmp_path):
    decoder = _finished_decoder(tmp_path, [3000, 4000], lookahead=True, end_pts=None)
    assert decoder.lookahead is False
    decoder.finish(2)
