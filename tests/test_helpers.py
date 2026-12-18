import pytest

from rtx_vsr import codecs
from rtx_vsr.codecs import _hevc_level
from rtx_vsr.config import SAME_RES_QUALITIES, UPSCALE_QUALITIES, _normalize_quality
from rtx_vsr.hdr import (
    HdrSettings,
    cll_sei_values,
    hdr10_sei_nals,
    insert_sei_before_irap_slice,
    parse_hdr_settings,
    patch_cll_sei,
)

# Golden prefix-SEI bytes for default parse_hdr_settings("on") (matching libx265 defaults):
#   MDCV (34 bytes): Annex-B 00000001 + NAL header 4e01 + payload_type 137 (0x89) + len 24 (0x18)
#     + BT.2020 G(8500,39850) B(6550,2300) R(35400,14600) WP(15635,16450)
#     + L(6800000, 1) with emulation-prevention 03 in min_luminance (00 00 03 00 01) + trailing 80
#   CLL (13 bytes): Annex-B 00000001 + NAL header 4e01 + payload_type 144 (0x90) + len 4 (0x04)
#     + MaxCLL 680 (0x02a8) + MaxFALL 300 (0x012c) + trailing 80
DEFAULT_MDCV_SEI = bytes.fromhex(
    "00 00 00 01 4e 01 89 18"
    "21 34 9b aa 19 96 08 fc 8a 48 39 08 3d 13 40 42"
    "00 67 c2 80 00 00 03 00 01 80"
)
DEFAULT_CLL_SEI = bytes.fromhex("00 00 00 01 4e 01 90 04 02 a8 01 2c 80")

# MP4 length-prefixed CLL SEI (4-byte big-endian length 9 + escaped NAL without Annex-B start).
PLACEHOLDER_CLL_MP4 = bytes.fromhex("00 00 00 09 4e 01 90 04 02 a8 01 2c 80")


def test_hdr10_sei_nals_default_golden_bytes():
    hdr = parse_hdr_settings("on")
    assert hdr is not None
    assert hdr10_sei_nals(hdr) == DEFAULT_MDCV_SEI + DEFAULT_CLL_SEI


def test_hdr10_sei_nals_emulation_prevention_for_min_luminance_one():
    hdr = parse_hdr_settings("on")
    assert hdr is not None
    sei = hdr10_sei_nals(hdr)
    mdcv = sei[:34]
    assert mdcv == DEFAULT_MDCV_SEI
    assert mdcv.endswith(bytes.fromhex("00 00 03 00 01 80"))
    rbsp_body = mdcv[4:]
    assert b"\x00\x00\x00" not in rbsp_body
    assert b"\x00\x00\x01" not in rbsp_body
    assert b"\x00\x00\x02" not in rbsp_body


def test_hdr10_sei_nals_without_emulation_prevention_at_min_luminance_1024():
    hdr = parse_hdr_settings(
        "on",
        master_display="G(8500,39850)B(6550,2300)R(35400,14600)WP(15635,16450)L(6800000,1024)",
    )
    assert hdr is not None
    expected_mdcv = bytes.fromhex(
        "00 00 00 01 4e 01 89 18"
        "21 34 9b aa 19 96 08 fc 8a 48 39 08 3d 13 40 42"
        "00 67 c2 80 00 00 04 00 80"
    )
    assert hdr10_sei_nals(hdr) == expected_mdcv + DEFAULT_CLL_SEI


def test_patch_cll_sei_overwrites_placeholders_in_place(tmp_path):
    hdr = parse_hdr_settings("on")
    assert hdr is not None
    prefix = b"\x00\x00\x00\x10ftypisom\x00\x00\x02\x00isom"
    mid = b"\xaa\xbb\xcc\xdd" * 8
    suffix = b"\x11\x22\x33\x44"
    mp4 = tmp_path / "video.mp4"
    mp4.write_bytes(prefix + PLACEHOLDER_CLL_MP4 + mid + PLACEHOLDER_CLL_MP4 + suffix)

    written = patch_cll_sei([mp4], hdr, measured_cll=540.2, measured_fall=120.1, expected=2)

    assert written == (541, 121)
    expected_cll = bytes.fromhex("00 00 00 09 4e 01 90 04 02 1d 00 79 80")
    assert mp4.read_bytes() == prefix + expected_cll + mid + expected_cll + suffix


@pytest.mark.parametrize(
    ("measured_cll", "measured_fall", "expected_values", "expected_hex"),
    [
        # 512 / 3 -> 02 00 00 03 triggers emulation prevention (length 10), so MaxCLL nudges to 513.
        (512.0, 3.0, (513, 3), "00 00 00 09 4e 01 90 04 02 01 00 03 80"),
        # 256 / 1 -> 01 00 00 01 triggers emulation prevention (length 10), so MaxCLL nudges to 257.
        (256.0, 1.0, (257, 1), "00 00 00 09 4e 01 90 04 01 01 00 01 80"),
        # 512 / 4 -> 02 00 00 04 has byte > 3, so length stays 9 without nudging.
        (512.0, 4.0, (512, 4), "00 00 00 09 4e 01 90 04 02 00 00 04 80"),
        # 512 / 256 -> 02 00 01 00 does not trigger emulation prevention, so length stays 9.
        (512.0, 256.0, (512, 256), "00 00 00 09 4e 01 90 04 02 00 01 00 80"),
    ],
)
def test_patch_cll_sei_keeps_escaped_length_near_multiples_of_256(
    tmp_path, measured_cll, measured_fall, expected_values, expected_hex
):
    hdr = parse_hdr_settings("on")
    assert hdr is not None
    mp4 = tmp_path / "seg.mp4"
    original = b"hdr!" + PLACEHOLDER_CLL_MP4 + b"tail!"
    mp4.write_bytes(original)

    written = patch_cll_sei([mp4], hdr, measured_cll=measured_cll, measured_fall=measured_fall, expected=1)

    assert written == expected_values
    updated = mp4.read_bytes()
    assert len(updated) == len(original)
    assert updated == b"hdr!" + bytes.fromhex(expected_hex) + b"tail!"


def test_patch_cll_sei_across_multiple_segment_files(tmp_path):
    hdr = parse_hdr_settings("on")
    assert hdr is not None
    seg0 = tmp_path / "seg0.mp4"
    seg1 = tmp_path / "seg1.mp4"
    seg0.write_bytes(b"\x01\x02" + PLACEHOLDER_CLL_MP4)
    seg1.write_bytes(PLACEHOLDER_CLL_MP4 + b"\x03\x04")

    written = patch_cll_sei([seg0, seg1], hdr, measured_cll=600.0, measured_fall=150.0, expected=2)

    assert written == (600, 150)
    expected_cll = bytes.fromhex("00 00 00 09 4e 01 90 04 02 58 00 96 80")
    assert seg0.read_bytes() == b"\x01\x02" + expected_cll
    assert seg1.read_bytes() == expected_cll + b"\x03\x04"


@pytest.mark.parametrize("expected", [0, 1, 3])
def test_patch_cll_sei_refuses_count_mismatch_without_modifying_files(tmp_path, capsys, expected):
    hdr = parse_hdr_settings("on")
    assert hdr is not None
    mp4 = tmp_path / "video.mp4"
    original = b"a" + PLACEHOLDER_CLL_MP4 + b"b" + PLACEHOLDER_CLL_MP4 + b"c"
    mp4.write_bytes(original)

    written = patch_cll_sei([mp4], hdr, measured_cll=500.0, measured_fall=100.0, expected=expected)

    assert written is None
    assert "WARNING: HDR10 MaxCLL/MaxFALL not patched" in capsys.readouterr().out
    assert mp4.read_bytes() == original


def test_patch_cll_sei_refuses_empty_or_missing_file(tmp_path, capsys):
    hdr = parse_hdr_settings("on")
    assert hdr is not None
    empty = tmp_path / "empty.mp4"
    empty.write_bytes(b"")
    missing = tmp_path / "missing.mp4"

    assert patch_cll_sei([empty], hdr, measured_cll=500.0, measured_fall=100.0, expected=1) is None
    assert "WARNING: HDR10 MaxCLL/MaxFALL not patched" in capsys.readouterr().out
    assert empty.read_bytes() == b""

    assert patch_cll_sei([missing], hdr, measured_cll=500.0, measured_fall=100.0, expected=1) is None
    assert "WARNING: HDR10 MaxCLL/MaxFALL not patched" in capsys.readouterr().out


def test_patch_cll_sei_refuses_when_no_replacement_matches_escaped_length(tmp_path, capsys):
    # Placeholder (512, 3) has escaped length 10, while 65535/100..65535/100 stays length 9.
    hdr = parse_hdr_settings("on", max_cll="512,3")
    assert hdr is not None
    placeholder = bytes.fromhex("00 00 00 0a 4e 01 90 04 02 00 00 03 03 80")
    mp4 = tmp_path / "video.mp4"
    mp4.write_bytes(placeholder)

    written = patch_cll_sei([mp4], hdr, measured_cll=65535.0, measured_fall=100.0, expected=1)

    assert written is None
    assert "WARNING: HDR10 MaxCLL/MaxFALL not patched" in capsys.readouterr().out
    assert mp4.read_bytes() == placeholder


def test_cll_sei_values_clamping_and_ordering():
    assert cll_sei_values(0.0, 0.0, (680, 300)) == (1, 1)
    assert cll_sei_values(99999.0, 100.0, (680, 300)) == (65535, 100)
    assert cll_sei_values(300.0, 500.0, (680, 300)) == (300, 300)


def test_insert_sei_before_irap_slice_places_after_headers_and_pic_timing():
    vps = b"\x00\x00\x00\x01\x40\x01\x0c\x01"
    sps = b"\x00\x00\x00\x01\x42\x01\x01\x01"
    pps = b"\x00\x00\x00\x01\x44\x01\xc0\xf0"
    pic_timing = b"\x00\x00\x00\x01\x4e\x01\x01\x02\x80"
    idr_slice = b"\x00\x00\x00\x01\x26\x01\xaf\x00"  # NAL type 19 (IDR_W_RADL)
    trailing_slice = b"\x00\x00\x00\x01\x26\x01\xde\xad"
    sei = DEFAULT_MDCV_SEI + DEFAULT_CLL_SEI

    packet = vps + sps + pps + pic_timing + idr_slice + trailing_slice
    patched = insert_sei_before_irap_slice(packet, sei)

    assert patched == vps + sps + pps + pic_timing + sei + idr_slice + trailing_slice


def test_insert_sei_before_irap_slice_preserves_three_byte_start_code():
    vps = b"\x00\x00\x00\x01\x40\x01\xaa"
    idr_short = b"\x00\x00\x01\x28\x01\xbb"  # NAL type 20 (IDR_N_LP) with 3-byte start code
    sei = DEFAULT_CLL_SEI

    assert insert_sei_before_irap_slice(vps + idr_short, sei) == vps + sei + idr_short


@pytest.mark.parametrize("nal_type", [16, 17, 18, 19, 20, 21])
def test_insert_sei_before_irap_slice_accepts_all_irap_nal_types(nal_type):
    header = bytes([0x00, 0x00, 0x00, 0x01, nal_type << 1, 0x01, 0x99])
    assert insert_sei_before_irap_slice(header, DEFAULT_CLL_SEI) == DEFAULT_CLL_SEI + header


@pytest.mark.parametrize("nal_type", [0, 1, 15, 22, 31])
def test_insert_sei_before_irap_slice_ignores_non_irap_vcl(nal_type):
    packet = bytes([0x00, 0x00, 0x00, 0x01, 0x40, 0x01, 0x00, 0x00, 0x00, 0x01, nal_type << 1, 0x01])
    assert insert_sei_before_irap_slice(packet, DEFAULT_CLL_SEI) == packet


def test_insert_sei_before_irap_slice_ignores_non_vcl_and_empty_packets():
    non_vcl = b"\x00\x00\x00\x01\x40\x01\x00\x00\x00\x01\x42\x01"
    assert insert_sei_before_irap_slice(non_vcl, DEFAULT_CLL_SEI) == non_vcl
    assert insert_sei_before_irap_slice(b"", DEFAULT_CLL_SEI) == b""


@pytest.mark.parametrize("value", [None, "", "off", "false", "no", "0", "none", " OFF "])
def test_parse_hdr_settings_off_values_return_none(value):
    assert parse_hdr_settings(value) is None


@pytest.mark.parametrize("value", ["on", "true", "yes", "1", "default", " ON "])
def test_parse_hdr_settings_on_values_return_reference_defaults(value):
    assert parse_hdr_settings(value) == HdrSettings(
        contrast=102,
        saturation=102,
        middle_gray=46,
        luminance=680,
        debanding=True,
        primaries=(8500, 39850, 6550, 2300, 35400, 14600, 15635, 16450),
        max_mastering_luminance=6800000,
        min_mastering_luminance=1,
        max_cll=680,
        max_fall=300,
        measure_cll=True,
    )


def test_parse_hdr_settings_custom_aliases_and_explicit_metadata():
    hdr = parse_hdr_settings(
        "contrast=0, saturation=200, middle_gray=10, max-luminance=2000, deband=off",
        master_display="G(8500, 39850) B(6550, 2300) R(35400, 14600) WP(15635, 16450) L(10000000, 50)",
        max_cll="1200, 250",
    )
    assert hdr == HdrSettings(
        contrast=0,
        saturation=200,
        middle_gray=10,
        luminance=2000,
        debanding=False,
        primaries=(8500, 39850, 6550, 2300, 35400, 14600, 15635, 16450),
        max_mastering_luminance=10000000,
        min_mastering_luminance=50,
        max_cll=1200,
        max_fall=250,
        measure_cll=False,
    )


@pytest.mark.parametrize("cll_str,expected", [("0,0", (0, 0)), ("0,300", (0, 300)), ("680,0", (680, 0))])
def test_parse_hdr_settings_allows_zero_unknown_cll_or_fall(cll_str, expected):
    hdr = parse_hdr_settings("luminance=400,middlegray=100", max_cll=cll_str)
    assert hdr is not None
    assert (hdr.max_cll, hdr.max_fall) == expected
    assert hdr.measure_cll is False


@pytest.mark.parametrize(
    ("truehdr", "master_display", "max_cll"),
    [
        ("off", "G(8500,39850)B(6550,2300)R(35400,14600)WP(15635,16450)L(6800000,1)", None),
        (None, None, "680,300"),
        ("contrast", None, None),
        ("=100", None, None),
        ("contrast=", None, None),
        ("contrast=100,", None, None),
        ("unknown=10", None, None),
        ("contrast=high", None, None),
        ("debanding=maybe", None, None),
        ("contrast=-1", None, None),
        ("contrast=201", None, None),
        ("saturation=201", None, None),
        ("middlegray=9", None, None),
        ("middlegray=101", None, None),
        ("maxluminance=399", None, None),
        ("maxluminance=2001", None, None),
        ("on", "bad-format", None),
        ("on", "G(50001,39850)B(6550,2300)R(35400,14600)WP(15635,16450)L(6800000,1)", None),
        ("on", "G(8500,39850)B(6550,2300)R(35400,14600)WP(15635,16450)L(100,100)", None),
        ("on", "G(8500,39850)B(6550,2300)R(35400,14600)WP(15635,16450)L(100000001,1)", None),
        ("on", None, "680"),
        ("on", None, "680,300,1"),
        ("on", None, "680,-1"),
        ("on", None, "65536,300"),
        ("on", None, "680,65536"),
        ("on", None, "300,680"),
    ],
)
def test_parse_hdr_settings_rejects_invalid_inputs(truehdr, master_display, max_cll):
    with pytest.raises(ValueError):
        parse_hdr_settings(truehdr, master_display=master_display, max_cll=max_cll)


def test_normalize_quality_splits_upscale_and_same_res_roles():
    expected_upscale = {
        "BICUBIC",
        "LOW",
        "MEDIUM",
        "HIGH",
        "ULTRA",
        "HIGHBITRATE_LOW",
        "HIGHBITRATE_MEDIUM",
        "HIGHBITRATE_HIGH",
        "HIGHBITRATE_ULTRA",
    }
    expected_same_res = {
        "DENOISE_LOW",
        "DENOISE_MEDIUM",
        "DENOISE_HIGH",
        "DENOISE_ULTRA",
        "DEBLUR_LOW",
        "DEBLUR_MEDIUM",
        "DEBLUR_HIGH",
        "DEBLUR_ULTRA",
    }
    assert UPSCALE_QUALITIES == expected_upscale
    assert SAME_RES_QUALITIES == expected_same_res
    assert UPSCALE_QUALITIES.isdisjoint(SAME_RES_QUALITIES)

    for mode in expected_upscale:
        normalized = _normalize_quality(mode)
        assert normalized in UPSCALE_QUALITIES
        assert normalized not in SAME_RES_QUALITIES

    for mode in expected_same_res:
        normalized = _normalize_quality(mode)
        assert normalized in SAME_RES_QUALITIES
        assert normalized not in UPSCALE_QUALITIES

    assert _normalize_quality(" highbitrate-ultra ") == "HIGHBITRATE_ULTRA"
    assert _normalize_quality("deblur-low") == "DEBLUR_LOW"


@pytest.mark.parametrize("bad_quality", ["", "STREAMING_MEDIUM", "STREAMING_ULTRA", "ULTRA_PLUS"])
def test_normalize_quality_rejects_unknown_and_unprobed_modes(bad_quality):
    with pytest.raises(ValueError, match="Unsupported quality"):
        _normalize_quality(bad_quality)


@pytest.mark.parametrize(
    ("width", "height", "expected"),
    [
        (1920, 1080, "5.1"),
        (3840, 2160, "5.1"),
        (4096, 2176, "5.1"),       # exact level 5.x MaxLumaPs: 8_912_896
        (8_912_896, 1, "5.1"),
        (4096, 2184, None),        # 8_945_664 > 8_912_896
        (4104, 2176, None),        # 8_930_304 > 8_912_896
        (8_912_897, 1, None),
        (7680, 4320, None),
    ],
)
def test_hevc_level_boundary_at_4096x2176(monkeypatch, width, height, expected):
    monkeypatch.setattr(codecs, "NVENC_LEVEL", "5.1")
    assert _hevc_level(width, height) == expected


def test_hevc_level_respects_configured_level_or_empty(monkeypatch):
    monkeypatch.setattr(codecs, "NVENC_LEVEL", "")
    assert _hevc_level(1920, 1080) is None

    monkeypatch.setattr(codecs, "NVENC_LEVEL", "5.0")
    assert _hevc_level(3840, 2160) == "5.0"
    assert _hevc_level(7680, 4320) is None


def test_encoder_qp_weights_packets_across_sessions():
    first, second = codecs._EncoderStats(), codecs._EncoderStats()
    first.record({"stats": {"frameAvgQP": 0}})
    first.record({"stats": {"frameAvgQP": 24}})
    second.record({"stats": {"frameAvgQP": 51}})
    assert codecs._EncoderStats.summary([first, second], 3) == "mean QP=25.00"


@pytest.mark.parametrize("stats", [None, {}, {"frameAvgQP": -1}, {"frameAvgQP": 255}])
def test_encoder_qp_does_not_report_partial_average(stats):
    session = codecs._EncoderStats()
    session.record({"stats": {"frameAvgQP": 20}})
    session.record({"stats": stats})
    assert session.summary([session], 2) == "mean QP unavailable (1/2 frames)"
