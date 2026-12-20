import importlib
probe = importlib.import_module("scripts.probe_frame_generation")


def test_strips_show_only_changes_the_detection_missed():
    # (change, frame index, MEDIUM fired, HIGH fired): the two largest changes are detected cuts.
    rows = [(0.9, 10, True, True), (0.8, 20, False, True), (0.3, 30, False, False),
            (0.2, 40, True, False), (0.1, 50, False, False)]
    assert probe._largest_undetected(rows, 2) == {30, 40}
