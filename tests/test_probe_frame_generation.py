import importlib
import subprocess
import sys

import pytest

probe = importlib.import_module("scripts.probe_frame_generation")


def _decoder(code: str):
    return subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)


def test_strips_show_only_changes_the_detection_missed():
    # (change, frame index, MEDIUM fired, HIGH fired): the two largest changes are detected cuts.
    rows = [(0.9, 10, True, True), (0.8, 20, False, True), (0.3, 30, False, False),
            (0.2, 40, True, False), (0.1, 50, False, False)]
    assert probe._largest_undetected(rows, 2) == {30, 40}


def test_a_failed_decoder_is_reported_at_the_end_of_its_output():
    frames = probe._read_frames(
        _decoder("import sys; sys.stdout.buffer.write(bytes(8)); sys.stdout.flush(); sys.exit(3)"), 4)
    assert next(frames) == bytes(4)
    assert next(frames) == bytes(4)
    with pytest.raises(RuntimeError, match="exit status 3"):
        next(frames)


def test_a_clean_decoder_ends_without_error():
    assert list(probe._read_frames(_decoder("import sys; sys.stdout.buffer.write(bytes(8))"), 4)) == [
        bytes(4), bytes(4)]


def test_closing_the_reader_early_is_not_a_decode_failure():
    proc = _decoder("import sys, time; sys.stdout.buffer.write(bytes(8)); sys.stdout.flush(); time.sleep(60)")
    frames = probe._read_frames(proc, 4)
    assert next(frames) == bytes(4)
    frames.close()
    assert proc.returncode is not None
