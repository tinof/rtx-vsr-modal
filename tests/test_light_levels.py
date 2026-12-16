"""Letterbox-aware MaxFALL and the logged MaxCLL p99.99 (F6.2), on synthetic frames.

The GPU accumulator keeps per-row non-black counts, per-crop frame means and a per-frame
percentile; these tests build those in plain Python from synthetic frames and check the
pure helpers
that turn them into the signalled and logged values. The torch path itself is compared
with the same reference when torch is installed (not in CI).
"""
import re
from itertools import accumulate

import pytest

from rtx_vsr.hdr import (
    _letterbox_depths,
    _letterbox_rows,
    _light_level_summary,
    _percentile_code,
    _write_light_levels,
    parse_hdr_settings,
)

NITS = [float(code) for code in range(1024)]  # identity table: code n is n nits
LOG_PREFIX = re.compile(
    r"HDR10 light levels: measured MaxCLL/MaxFALL [\d.]+/[\d.]+ nits; "
    r"written \d+/\d+ \((measured|explicit max_cll|static fallback)\)"
)


def _letterboxed_rows(height, top, bottom, active_nits, ramp=0.0):
    """Row nits means of one frame: `top`/`bottom` black bar rows around a lit picture."""
    rows = [0.0] * height
    for r in range(top, height - bottom):
        rows[r] = active_nits + ramp * (r - top)
    return rows


def _sampled(width):
    return len(range(0, width, 10))  # LETTERBOX_COLUMN_STEP


def _job_sums(frames, width):
    """Per-row peak non-black counts and per-crop brightest frame means, as the accumulator
    keeps them.

    Written from the definition (mean of rows [d_i, H - d_j) over all pixels), not from the
    torch code. Each frame is a list of rows; a row is its nits mean, or (mean, fraction of
    its sampled pixels that are non-black). A bare mean is fully non-black when above 0.
    """
    height = len(frames[0])
    depths = _letterbox_depths(height)
    sampled = _sampled(width)
    row_peaks = [0] * height
    crop_falls = [[0.0] * len(depths) for _ in depths]
    for frame in frames:
        rows = [row if isinstance(row, tuple) else (row, 1.0 if row > 0 else 0.0) for row in frame]
        lit = [round(fraction * sampled) for _, fraction in rows]
        row_peaks = [max(a, b) for a, b in zip(row_peaks, lit)]
        sums = [mean * width for mean, _ in rows]
        csum = [0.0, *accumulate(sums)]
        for i, top in enumerate(depths):
            for j, bottom in enumerate(depths):
                area = (height - top - bottom) * width
                mean = (csum[height - bottom] - csum[top]) / area
                crop_falls[i][j] = max(crop_falls[i][j], mean)
    return row_peaks, crop_falls


def _summary(frames, width, max_code=900, percentile_code=0):
    row_peaks, crop_falls = _job_sums(frames, width)
    return _light_level_summary(max_code, percentile_code, row_peaks, crop_falls,
                                _sampled(width), NITS)


def _subsampled_hist(height, width, pixels):
    """1024-bin code histogram of the 1/16 subsample ([::4, ::4]) of a frame that is code
    0 except for `pixels` {(row, col): code}, as the accumulator bins each frame."""
    hist = [0.0] * 1024
    hist[0] = len(range(0, height, 4)) * len(range(0, width, 4))
    for (row, col), code in pixels.items():
        if row % 4 == 0 and col % 4 == 0:
            hist[0] -= 1
            hist[code] += 1
    return hist


def test_letterboxed_239_frame_gives_active_area_average():
    # 2.39:1 in 16:9 at 216 rows: 160 picture rows, 28-row bars (the grid is exact here).
    height, width, bar = 216, 384, 28
    frame = _letterboxed_rows(height, bar, bar, active_nits=200.0, ramp=0.5)
    active = frame[bar:height - bar]
    active_mean = sum(active) / len(active)
    assert _sampled(width) == 39

    _, fall, _, area = _summary([frame], width)

    assert area == (bar, bar, height)
    assert fall == pytest.approx(active_mean)
    full_mean = sum(frame) / height
    assert fall / full_mean == pytest.approx(height / (height - 2 * bar))


def test_letterbox_at_4k_rounds_toward_counting_black_rows():
    # Uneven 276/277-row bars at 2160 rows; the grid steps are 4.2 rows, so 274 per edge.
    height, width = 2160, 64
    frame = _letterboxed_rows(height, 276, 277, active_nits=150.0)

    _, fall, _, (top, bottom, rows) = _summary([frame], width)

    assert (top, bottom, rows) == (274, 274, 2160)
    assert 0.99 * 150.0 <= fall <= 150.0
    assert fall / (sum(frame) / height) == pytest.approx(1.34, abs=0.01)


def test_job_wide_bars_ignore_rows_that_are_dark_only_in_some_frames():
    # Frame B is a night sky: 100 dark rows under the top bar. They are lit in frame A,
    # so they are picture, not bar, and B's average is not inflated by cutting them.
    height, width, bar = 216, 384, 28
    frame_a = _letterboxed_rows(height, bar, bar, active_nits=120.0)
    frame_b = _letterboxed_rows(height, bar, bar, active_nits=100.0)
    frame_b[bar:bar + 100] = [0.0] * 100

    _, fall, _, area = _summary([frame_a, frame_b], width)

    assert area == (bar, bar, height)
    assert fall == pytest.approx(120.0)


def test_sparse_bar_noise_still_counts_and_a_lit_edge_row_stops_detection():
    # hdr-analyze's rule: a row is picture once 10% of its samples are non-black
    # (4 of 39 at 384 columns sampled every 10th).
    sampled = _sampled(384)
    bars = [0] * 28
    noisy = [3] * 28  # 3 of 39 non-black samples: still a bar
    picture = [sampled] * 160
    assert _letterbox_rows(noisy + picture + bars, sampled) == (28, 28)
    edge = [4] + [0] * 27  # 4 of 39 next to the picture (ringing): picture
    assert _letterbox_rows(bars + picture + edge, sampled) == (28, 27)
    assert _letterbox_rows([0] * 216, sampled) == (0, 0)


def test_dark_picture_rows_are_not_cut_as_bars():
    # A night sky at 0.01 nits in every frame is dark but not black: it stays picture,
    # and the average is not inflated by dropping it.
    height, width, bar = 216, 384, 28
    frame = _letterboxed_rows(height, bar, bar, active_nits=100.0)
    frame[bar:bar + 40] = [0.01] * 40

    _, fall, _, area = _summary([frame], width)

    assert area == (bar, bar, height)
    assert fall == pytest.approx(sum(frame) / (height - 2 * bar))


def test_one_sided_bar_and_bars_deeper_than_the_grid(capsys):
    height, width = 216, 384
    # Only a top bar (burned-in subtitles light the bottom bar): bottom stays 0.
    frame = _letterboxed_rows(height, 28, 0, active_nits=100.0)
    summary = _summary([frame], width)
    assert summary[3] == (28, 0, height)
    hdr = parse_hdr_settings("on", max_cll="1000,400")
    _write_light_levels(hdr, summary, True, [], 0)
    assert "MaxFALL excludes letterbox rows 28 top / 0 bottom of 216." in capsys.readouterr().out
    # Bars deeper than height // 4 are clamped to the deepest candidate crop.
    frame = _letterboxed_rows(height, 80, 80, active_nits=100.0)
    _, fall, _, area = _summary([frame], width)
    assert area == (54, 54, height)
    assert fall == pytest.approx(100.0 * 56 / 108)


def test_all_dark_job_uses_the_full_frame():
    assert _letterbox_rows([0.0] * 216, 384) == (0, 0)
    _, fall, _, area = _summary([[0.0] * 216], 384, max_code=0)
    assert fall == 0.0
    assert area == (0, 0, 216)


def test_unbarred_frame_uses_the_full_frame():
    frame = _letterboxed_rows(216, 0, 0, active_nits=80.0)
    _, fall, _, area = _summary([frame], 384)
    assert area == (0, 0, 216)
    assert fall == pytest.approx(80.0)


def test_percentile_code_ignores_rare_overshoot():
    hist = [0.0] * 1024
    hist[700] = 1_000_000
    hist[900] = 50  # 0.005% of the samples: above the 99.99th percentile
    assert _percentile_code(hist, 0.9999) == 700
    hist[900] = 200  # 0.02%: inside it
    assert _percentile_code(hist, 0.9999) == 900
    assert _percentile_code([0.0] * 1024, 0.9999) == 0
    # Rank boundary: the 10,000th of 10,000 samples is at 0.9999 * total exactly.
    boundary = [0.0] * 1024
    boundary[700], boundary[900] = 9_999, 1
    assert _percentile_code(boundary, 0.9999) == 700


def test_overshoot_pixels_in_a_4k_frame_leave_p9999_below_the_raw_max():
    # 3840x2160 TrueHDR frame: picture at code 700, 40 overshoot pixels at code 900 on the
    # subsample grid. 40 of 518,400 samples is under 0.01%, so p99.99 stays at 700.
    height, width = 2160, 3840
    pixels = {(r, c): 700 for r in range(280, 1880, 4) for c in range(0, width, 4)}
    pixels.update({(400, 4 * k): 900 for k in range(40)})
    hist = _subsampled_hist(height, width, pixels)
    code = _percentile_code(hist, 0.9999)
    assert code == 700
    assert NITS[code] < NITS[max(pixels.values())]


def test_logged_p9999_sits_below_the_signalled_raw_max(capsys):
    # TrueHDR overshoot: a few pixels at code 900 set the raw max; p99.99 stays at 700.
    hdr = parse_hdr_settings("on", max_cll="1000,400")
    assert hdr is not None and not hdr.measure_cll
    frame = _letterboxed_rows(216, 28, 28, active_nits=200.0)
    summary = _summary([frame], 384, max_code=900, percentile_code=700)

    written = _write_light_levels(hdr, summary, True, [], 0)

    out = capsys.readouterr().out.strip()
    assert written == (1000, 400)
    assert summary[2] < summary[0]
    assert out == (
        "HDR10 light levels: measured MaxCLL/MaxFALL 900.0/200.0 nits; written 1000/400 "
        "(explicit max_cll); MaxCLL p99.99 700.0 nits; "
        "MaxFALL excludes letterbox rows 28 top / 28 bottom of 216."
    )
    assert LOG_PREFIX.match(out)


def test_measured_light_levels_are_patched_with_the_active_area_fall(tmp_path, capsys):
    # Placeholder CLL SEI (680, 300) as an mp4 length-prefixed NAL, as in test_helpers.py.
    placeholder = bytes.fromhex("00 00 00 09 4e 01 90 04 02 a8 01 2c 80")
    mp4 = tmp_path / "video.mp4"
    mp4.write_bytes(b"x" + placeholder + b"y")
    hdr = parse_hdr_settings("on")
    assert hdr is not None and hdr.measure_cll
    frame = _letterboxed_rows(216, 28, 28, active_nits=120.0)
    summary = _summary([frame], 384, max_code=540)

    written = _write_light_levels(hdr, summary, True, [mp4], 1)

    assert written == (540, 120)
    assert mp4.read_bytes() == b"x" + bytes.fromhex("00 00 00 09 4e 01 90 04 02 1c 00 78 80") + b"y"
    out = capsys.readouterr().out
    assert LOG_PREFIX.search(out)
    assert "(measured); MaxCLL p99.99 0.0 nits; MaxFALL excludes letterbox rows 28 top" in out


def test_unmeasured_job_keeps_the_placeholder_and_logs_full_frame(capsys):
    hdr = parse_hdr_settings("on")
    assert hdr is not None
    written = _write_light_levels(hdr, (0.0, 0.0, 0.0, (0, 0, 0)), False, [], 0)
    out = capsys.readouterr().out
    assert written == (hdr.max_cll, hdr.max_fall)
    assert "WARNING: HDR10 light levels were not measured" in out
    assert "(static fallback); MaxCLL p99.99 0.0 nits; MaxFALL over the full frame" in out


def test_unmeasured_slots_fall_back_to_the_placeholder(capsys):
    torch = pytest.importorskip("torch")  # noqa: F841 -- _HdrLightLevels builds a table
    from rtx_vsr.hdr import _HdrLightLevels, _signal_light_levels

    hdr = parse_hdr_settings("on")
    # A segmented slot that never got an encoder holds an accumulator with no frames.
    written = _signal_light_levels(hdr, [_HdrLightLevels("cpu")], [], 0)
    assert written == (hdr.max_cll, hdr.max_fall)
    assert "WARNING: HDR10 light levels were not measured" in capsys.readouterr().out


def test_probe_namespace_resolves_the_light_level_helpers():
    # scripts/probe_truehdr.py execs these helpers' source without the module's imports.
    import dataclasses
    import subprocess
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import probe_truehdr

    ns = {"subprocess": subprocess, "dataclasses": dataclasses}
    exec(probe_truehdr._helper_source()["source"], ns)  # noqa: S102
    frame = _letterboxed_rows(216, 28, 28, active_nits=200.0)
    row_peaks, crop_falls = _job_sums([frame], 384)
    summary = ns["_light_level_summary"](900, 700, row_peaks, crop_falls, _sampled(384), NITS)
    assert summary == _summary([frame], 384, percentile_code=700)


def _codes_frame(torch, height, width, bar, level, overshoot=()):
    codes = torch.zeros((height, width), dtype=torch.int32)
    codes[bar:height - bar] = level
    for row, col in overshoot:
        codes[row, col] = 1000
    return codes


def test_gpu_accumulator_matches_the_reference():
    torch = pytest.importorskip("torch")
    from rtx_vsr.hdr import _HdrLightLevels

    height, width, bar = 2160, 3840, 276
    overshoot = [(400, 4 * k) for k in range(40)]
    first = _codes_frame(torch, height, width, bar, 600, overshoot)
    second = _codes_frame(torch, height, width, bar, 650)
    second[bar:bar + 300] = 0  # a dark sky: picture rows, not bar
    slots = [_HdrLightLevels("cpu"), _HdrLightLevels("cpu"), _HdrLightLevels("cpu")]
    slots[0].update(first, first // 2, first // 3)
    slots[1].update(second, second // 2, second // 3)  # slot 2 never sees a frame

    cll, fall, p9999, area = _HdrLightLevels.combine(slots)

    table = slots[0].table.tolist()
    sampled = _sampled(width)
    frames = [
        [
            (sum(table[c] for c in row) / width, sum(c > 10 for c in row[::10]) / sampled)
            for row in codes.tolist()
        ]
        for codes in (first, second)
    ]
    _, ref_fall, _, ref_area = _summary(frames, width)
    assert area == ref_area == (274, 274, height)
    assert fall == pytest.approx(ref_fall, rel=1e-6)
    assert cll == pytest.approx(table[1000])
    assert p9999 == pytest.approx(table[650])  # the brighter frame's p99.99, not the overshoot
    assert p9999 < cll
