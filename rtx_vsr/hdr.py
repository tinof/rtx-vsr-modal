import dataclasses
import math
import mmap
import os
import re
import struct
from pathlib import Path


# SDR->HDR10 output (nvvfx.TrueHDR). The defaults reproduce the reference StaxRip/NVEncC
# settings this feature was built to match:
#   --vpp-ngx-truehdr contrast=102,saturation=102,middlegray=46,maxluminance=680
#   --master-display "G(8500,39850)B(6550,2300)R(35400,14600)WP(15635,16450)L(6800000,1)"
#   --max-cll "680,300"
# NVEncC passes the four tunables 1:1 to the same NGX feature, with the same ranges.
# The mastering primaries are BT.2020 (not P3) with a D65 white point; the mastering peak
# and MaxCLL follow maxluminance unless given explicitly.
TRUEHDR_DEFAULTS = {"contrast": 102, "saturation": 102, "middlegray": 46, "maxluminance": 680}
TRUEHDR_RANGES = {
    "contrast": (0, 200), "saturation": (0, 200), "middlegray": (10, 100), "maxluminance": (400, 2000),
}
TRUEHDR_KEY_ALIASES = {
    "contrast": "contrast", "saturation": "saturation",
    "middlegray": "middlegray", "middle_gray": "middlegray",
    "maxluminance": "maxluminance", "luminance": "maxluminance", "max_luminance": "maxluminance",
}
DEFAULT_MASTER_PRIMARIES = (8500, 39850, 6550, 2300, 35400, 14600, 15635, 16450)  # G, B, R, WP
DEFAULT_MASTER_MIN_LUMINANCE = 1  # 0.0001 cd/m2
DEFAULT_MAX_FALL = 300
_ON_VALUES = frozenset({"on", "true", "yes", "1", "default"})
_OFF_VALUES = frozenset({"", "off", "false", "no", "0", "none"})


class HdrRequestError(ValueError):
    """An HDR10 request that cannot be honoured for this input (reported as HTTP 400)."""


@dataclasses.dataclass(frozen=True)
class HdrSettings:
    """TrueHDR tunables plus the HDR10 static metadata written into the stream."""

    contrast: int
    saturation: int
    middle_gray: int
    luminance: int
    debanding: bool
    # Mastering display: G, B, R, white point x/y in 0.00002 units (HEVC MDCV order).
    primaries: tuple[int, ...]
    max_mastering_luminance: int  # 0.0001 cd/m2
    min_mastering_luminance: int  # 0.0001 cd/m2
    # Written at encode time. With measure_cll these are only the placeholder (the old
    # static default); patch_cll_sei() replaces them with the measured values after the
    # encode, and they stay in the file only if that patch is refused (with a WARNING).
    max_cll: int
    max_fall: int
    measure_cll: bool  # no explicit max_cll: signal the light levels measured per job

    def describe(self) -> str:
        cll = ("measured" if self.measure_cll
               else f"{self.max_cll}/{self.max_fall}")
        return (
            f"truehdr(contrast={self.contrast}, saturation={self.saturation}, "
            f"middlegray={self.middle_gray}, maxluminance={self.luminance}, "
            f"debanding={'on' if self.debanding else 'off'}; "
            f"master L {self.max_mastering_luminance / 10000:g}/"
            f"{self.min_mastering_luminance / 10000:g} nits, "
            f"MaxCLL/MaxFALL {cll})"
        )


def parse_hdr_settings(truehdr: str | None, master_display: str | None = None,  # noqa: PLR0915 -- E1.15
                       max_cll: str | None = None) -> HdrSettings | None:
    """Validate the HDR form fields without importing nvvfx (the web tier has no GPU image).

    `truehdr` is empty/"off" for SDR output, "on" for the defaults, or NVEncC
    --vpp-ngx-truehdr syntax: "contrast=102,saturation=102,middlegray=46,maxluminance=680",
    plus "debanding=on|off". `master_display` takes the NVEncC/x265 --master-display string
    and `max_cll` "MaxCLL,MaxFALL"; both are only valid together with `truehdr`. An empty
    `max_cll` means "measure it": the job signals the MaxCLL/MaxFALL of its own frames.
    0 is HDR10's "unknown", so either value may be 0.
    """
    raw = (truehdr or "").strip()
    master_raw = (master_display or "").strip()
    cll_raw = (max_cll or "").strip()
    if raw.lower() in _OFF_VALUES:
        if master_raw or cll_raw:
            raise ValueError("master_display and max_cll apply only together with truehdr.")
        return None

    values = dict(TRUEHDR_DEFAULTS)
    debanding = True
    if raw.lower() not in _ON_VALUES:
        for item in raw.split(","):
            key, sep, value = item.partition("=")
            key = key.strip().lower().replace("-", "_")
            value = value.strip().lower()
            if not sep or not key or not value:
                raise ValueError(f"truehdr: expected key=value pairs, got {item.strip()!r}.")
            if key in {"debanding", "deband"}:
                if value not in _ON_VALUES | _OFF_VALUES:
                    raise ValueError(f"truehdr: debanding must be on or off, got {value!r}.")
                debanding = value in _ON_VALUES
                continue
            name = TRUEHDR_KEY_ALIASES.get(key)
            if name is None:
                raise ValueError(
                    f"truehdr: unknown key {key!r}; use contrast, saturation, middlegray, "
                    "maxluminance and debanding."
                )
            try:
                values[name] = int(value)
            except ValueError:
                raise ValueError(f"truehdr: {name} must be an integer, got {value!r}.") from None
    for name, (low, high) in TRUEHDR_RANGES.items():
        if not low <= values[name] <= high:
            raise ValueError(f"truehdr: {name} must be in [{low}, {high}], got {values[name]}.")
    luminance = values["maxluminance"]

    if master_raw:
        compact = "".join(master_raw.split()).upper()
        match = re.fullmatch(
            r"G\((\d+),(\d+)\)B\((\d+),(\d+)\)R\((\d+),(\d+)\)WP\((\d+),(\d+)\)L\((\d+),(\d+)\)",
            compact,
        )
        if match is None:
            raise ValueError(
                "master_display must look like "
                "G(x,y)B(x,y)R(x,y)WP(x,y)L(max,min), as in NVEncC/x265 --master-display."
            )
        numbers = [int(group) for group in match.groups()]
        primaries, (max_l, min_l) = tuple(numbers[:8]), numbers[8:]
        if any(value > 50000 for value in primaries):
            raise ValueError("master_display: chromaticities are in 0.00002 units, at most 50000.")
        if not 0 <= min_l < max_l <= 10000 * 10000:
            raise ValueError(
                "master_display: L(max,min) is in 0.0001 cd/m2 with min < max <= 10000 nits."
            )
    else:
        primaries = DEFAULT_MASTER_PRIMARIES
        max_l, min_l = luminance * 10000, DEFAULT_MASTER_MIN_LUMINANCE

    if cll_raw:
        parts = [part.strip() for part in cll_raw.split(",")]
        if len(parts) != 2 or not all(part.isdigit() for part in parts):
            raise ValueError('max_cll must be "MaxCLL,MaxFALL" in nits, e.g. "680,300".')
        cll, fall = (int(part) for part in parts)
        if cll > 65535 or fall > 65535:
            raise ValueError("max_cll: MaxCLL and MaxFALL must be at most 65535.")
        if cll and fall and fall > cll:
            raise ValueError("max_cll: MaxFALL cannot exceed MaxCLL (0 means unknown).")
        measure = False
    else:
        # Placeholder written at encode time and replaced after it (patch_cll_sei).
        cll, fall = luminance, min(DEFAULT_MAX_FALL, luminance)
        measure = True

    return HdrSettings(
        contrast=values["contrast"], saturation=values["saturation"],
        middle_gray=values["middlegray"], luminance=luminance, debanding=debanding,
        primaries=primaries, max_mastering_luminance=max_l, min_mastering_luminance=min_l,
        max_cll=cll, max_fall=fall, measure_cll=measure,
    )


_ANNEXB_START = b"\x00\x00\x00\x01"


def _escape_rbsp(rbsp: bytes) -> bytes:
    """HEVC emulation prevention: a 03 after every 00 00 that precedes a byte <= 03."""
    escaped = bytearray()
    zeros = 0
    for byte in rbsp:
        if zeros >= 2 and byte <= 3:
            escaped.append(3)
            zeros = 0
        escaped.append(byte)
        zeros = zeros + 1 if byte == 0 else 0
    return bytes(escaped)


def _sei_nal(payload_type: int, payload: bytes) -> bytes:
    """One Annex-B prefix SEI NAL unit (type 39) carrying a single SEI message."""
    rbsp = bytes([payload_type, len(payload)]) + payload + b"\x80"  # + rbsp_trailing_bits
    # Emulation prevention over everything after the NAL header. The default minimum
    # mastering luminance (1) is 00 00 00 01 in the payload -- a start code otherwise.
    return _ANNEXB_START + b"\x4e\x01" + _escape_rbsp(rbsp)


def _cll_sei_nal(max_cll: int, max_fall: int) -> bytes:
    """The content light level SEI (payload 144) as an Annex-B NAL unit."""
    return _sei_nal(144, struct.pack(">2H", max_cll, max_fall))


def hdr10_sei_nals(hdr: HdrSettings) -> bytes:
    """Mastering display colour volume (137) and content light level (144), one NAL each.

    Separate NAL units, as x265 writes them; NVENC's own picture-timing SEI must not share
    a NAL unit with other payload types.
    """
    mdcv = struct.pack(
        ">8H2I", *hdr.primaries, hdr.max_mastering_luminance, hdr.min_mastering_luminance
    )
    return _sei_nal(137, mdcv) + _cll_sei_nal(hdr.max_cll, hdr.max_fall)


def insert_sei_before_irap_slice(packet: bytes, sei: bytes) -> bytes:
    """Insert `sei` ahead of the first slice of an IRAP access unit; other packets unchanged.

    The SEI goes after the parameter sets and any SEI NVENC wrote (picture timing), just
    before the first VCL NAL unit, which is where a prefix SEI belongs. Only the NAL
    headers ahead of the first slice are scanned; slice data is never walked in Python.
    IRAP is decided from the NAL type (16-21), so the periodic IDRs and every segment's
    FORCEIDR frame are covered alike.
    """
    index = packet.find(b"\x00\x00\x01")
    while index != -1 and index + 3 < len(packet):
        nal_type = (packet[index + 3] >> 1) & 0x3F
        if nal_type < 32:  # first VCL NAL unit of the access unit
            if not 16 <= nal_type <= 21:
                return packet
            cut = index - 1 if index > 0 and packet[index - 1] == 0 else index
            return packet[:cut] + sei + packet[cut:]
        index = packet.find(b"\x00\x00\x01", index + 3)
    return packet


def cll_sei_values(measured_cll: float, measured_fall: float,
                   placeholder: tuple[int, int]) -> tuple[int, int] | None:
    """The MaxCLL/MaxFALL to write over `placeholder`, or None if no value fits in place.

    Rounded up, clamped to 1..65535, MaxFALL <= MaxCLL. The patch overwrites bytes in
    place, so the escaped NAL must be exactly as long as the placeholder's. Where emulation
    prevention changes the length (MaxCLL 512 / MaxFALL 3 is 02 00 00 03, which gains a
    03), MaxCLL is nudged up one nit at a time: far below the measurement's own precision.
    """
    target = len(_cll_sei_nal(*placeholder))
    cll = min(max(math.ceil(measured_cll), 1), 65535)
    fall = min(max(math.ceil(measured_fall), 1), cll)
    for _ in range(8):
        if len(_cll_sei_nal(cll, fall)) == target:
            return cll, fall
        if cll == 65535:
            break
        cll += 1
    return None


def patch_cll_sei(paths, hdr: HdrSettings, measured_cll: float, measured_fall: float,
                  expected: int) -> tuple[int, int] | None:
    """Overwrite the placeholder CLL SEI in local mp4 intermediates with measured values.

    The encode wrote `hdr.max_cll`/`hdr.max_fall` into every IRAP's CLL SEI before the
    light levels were known. In an mp4 the NAL unit is length-prefixed, so the search
    pattern is the 4-byte big-endian length plus the escaped NAL. Every file is scanned
    first; only if the total number of matches equals `expected` (the SEIs actually
    inserted) is anything written, at the same offsets and the same length. Returns the
    written (MaxCLL, MaxFALL), or None after a WARNING, with the files untouched and the
    placeholder values still in them. Never raises for a refusal: the job still succeeds.
    """
    placeholder = (hdr.max_cll, hdr.max_fall)

    def refuse(cause: str) -> None:
        print(
            f"WARNING: HDR10 MaxCLL/MaxFALL not patched ({cause}); the output keeps the "
            f"static placeholder {placeholder[0]}/{placeholder[1]} nits instead of the measured "
            "values. Pass max_cll explicitly to choose them."
        )

    values = cll_sei_values(measured_cll, measured_fall, placeholder)
    if values is None:
        refuse(f"no value near {measured_cll:.1f}/{measured_fall:.1f} keeps the SEI length")
        return None
    old = _cll_sei_nal(*placeholder)[len(_ANNEXB_START):]
    new = _cll_sei_nal(*values)[len(_ANNEXB_START):]
    if len(old) != len(new):  # cll_sei_values guarantees this; never write otherwise
        refuse("escaped SEI lengths differ")
        return None
    pattern = struct.pack(">I", len(old)) + old
    replacement = struct.pack(">I", len(new)) + new
    if expected <= 0:
        refuse("no CLL SEI was inserted during the encode")
        return None

    hits: list[tuple[str, list[int]]] = []
    for path in paths:
        offsets: list[int] = []
        try:
            with open(path, "rb") as handle, mmap.mmap(
                handle.fileno(), 0, access=mmap.ACCESS_READ
            ) as view:
                at = view.find(pattern)
                while at != -1:
                    offsets.append(at)
                    at = view.find(pattern, at + len(pattern))
        except (OSError, ValueError) as exc:  # ValueError: mmap of an empty file
            refuse(f"cannot scan {Path(path).name}: {exc}")
            return None
        hits.append((os.fspath(path), offsets))
    found = sum(len(offsets) for _, offsets in hits)
    if found != expected:
        refuse(f"found {found} placeholder CLL SEIs in the intermediates, expected {expected}")
        return None

    if replacement != pattern:
        for path, offsets in hits:
            if not offsets:
                continue
            fd = os.open(path, os.O_RDWR)
            try:
                for at in offsets:
                    os.pwrite(fd, replacement, at)
                os.fsync(fd)
            finally:
                os.close(fd)
    return values


SDR_VUI_BSF = ("hevc_metadata=colour_primaries=1:transfer_characteristics=1"
               ":matrix_coefficients=1:video_full_range_flag=0")
# chroma_sample_loc_type=2 (top-left) is what _hdr10_to_p010 actually samples, unlike
# NVEncC, which signals 2 from --chromaloc 2 while its 4:2:0 kernel samples type 0.
HDR_VUI_BSF = ("hevc_metadata=colour_primaries=9:transfer_characteristics=16"
               ":matrix_coefficients=9:video_full_range_flag=0:chroma_sample_loc_type=2")


def _remux_color_args(hdr: HdrSettings | None) -> list[str]:
    """Colour signalling for the final `-c:v copy` remux.

    NVENC writes no colour description, so hevc_metadata rewrites the SPS VUI. HDR also
    sets the output stream's colour fields, which is what makes the mp4 muxer write a
    `colr` (nclx) box -- hevc_metadata alone edits only the bitstream, and players that
    trust the container would treat the file as SDR. The SDR arguments are the old ones exactly, so
    this remux leaves SDR output as it was. This copy remux has no way to attach the side data
    ffmpeg's mp4 muxer would need for `mdcv`/`clli` boxes; the in-band SEI carries them, as it
    does in NVEncC's output.
    """
    if hdr is None:
        return ["-bsf:v", SDR_VUI_BSF]
    return [
        "-bsf:v", HDR_VUI_BSF,
        "-color_primaries", "bt2020", "-color_trc", "smpte2084",
        "-colorspace", "bt2020nc", "-color_range", "tv",
    ]


def _rgb_to_p010(rgb):
    """(H,W,3) float [0,1] CUDA tensor -> P010 (H*3//2, W) uint16 CUDA tensor.

    BT.709, limited (TV) range, 10-bit values left-shifted into the high bits, which is
    what P010 means. This replaces ffmpeg's CPU swscale rgb24->p010 conversion; doing it
    here is what lets the frame go straight from VSR into NVENC without touching the host.
    Verified against a decode round-trip: max channel error 3/255 at cq 18.
    """
    import torch

    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    cb = (b - y) / 1.8556
    cr = (r - y) / 1.5748

    y10 = (64.0 + 876.0 * y).round().clamp(0, 1023)
    # 4:2:0 chroma by 2x2 box average.
    cb10 = (512.0 + 896.0 * cb.unfold(0, 2, 2).unfold(1, 2, 2).mean(dim=(-2, -1))).round().clamp(0, 1023)
    cr10 = (512.0 + 896.0 * cr.unfold(0, 2, 2).unfold(1, 2, 2).mean(dim=(-2, -1))).round().clamp(0, 1023)

    height, width = y10.shape
    # torch has no uint16 left-shift on CUDA, so scale by 64 (<<6) in int32 and cast last.
    packed = torch.empty((height * 3 // 2, width), dtype=torch.int32, device=rgb.device)
    packed[:height] = y10.to(torch.int32)
    uv = packed[height:].view(height // 2, width // 2, 2)
    uv[..., 0] = cb10.to(torch.int32)
    uv[..., 1] = cr10.to(torch.int32)
    return (packed * 64).to(torch.uint16)


# Packed R10G10B10A2 words (nvvfx RGB10A2 and TrueHDR output; also ffmpeg's x2bgr10le):
# R in bits 0-9, G 10-19, B 20-29, alpha 30-31. torch has few uint32 ops on CUDA, so the
# bit work runs on an int32 view: alpha=3 sets the sign bit, which the masks drop again.
RGB10A2_ALPHA = -0x40000000  # 3 << 30 as int32


def _unpack_rgb10a2(packed):
    """(H,W) uint32 RGB10A2 CUDA tensor -> (3,H,W) float32 in [0,1] (code / 1023)."""
    import torch

    words = packed.view(torch.int32)
    channels = [(words >> shift) & 0x3FF for shift in (0, 10, 20)]
    return torch.stack(channels).to(torch.float32).div_(1023.0)


def _rgb10a2_alpha_ok(packed):
    """0-d CUDA bool tensor: every word carries alpha 3 (a wrong layout fails loudly)."""
    import torch

    return (((packed.view(torch.int32) >> 30) & 3) == 3).all()


def _pq_nits_table(device):
    """1024-entry ST 2084 EOTF: full-range 10-bit PQ code -> cd/m2."""
    import torch

    m1, m2 = 2610 / 16384, 2523 / 4096 * 128
    c1, c2, c3 = 3424 / 4096, 2413 / 4096 * 32, 2392 / 4096 * 32
    e = torch.arange(1024, dtype=torch.float64) / 1023.0
    p = e.pow(1 / m2)
    nits = 10000.0 * ((p - c1).clamp(min=0) / (c2 - c3 * p)).pow(1 / m1)
    return nits.to(torch.float32).to(device)


# Letterbox-aware MaxFALL (F6.2), with hdr-analyze's row rule (hdr_analyzer_mvp/src/crop.rs):
# a row is picture when at least LETTERBOX_MIN_LIT of its pixels sampled every
# LETTERBOX_COLUMN_STEP columns are non-black, that is above 1% of the signal (PQ code 11,
# about 0.003 nits). Here it holds job-wide: a row lit in any frame is picture, the union of
# every frame's crop. Bars are the rows counted in from the top and bottom edges that never
# were. Candidate crops run from 0 to H/4 rows per edge in H/(4 * LETTERBOX_STEPS) steps;
# the deepest candidate inside the bars is used, so a few black rows may still count
# (under 0.5% low at 2160 rows).
# MaxCLL keeps the raw maximum as the signalled value. The log also prints the brightest
# frame's CLL_PERCENTILE code (per frame, from a 1/16 subsample), like hdr-analyze's
# percentile peak estimator; it is never written.
LETTERBOX_BLACK_CODE = 10  # non-black: code > 1% of 1023
LETTERBOX_MIN_LIT = 0.10
LETTERBOX_COLUMN_STEP = 10
LETTERBOX_STEPS = 128
CLL_PERCENTILE = 0.9999


def _letterbox_depths(height: int) -> list[int]:
    """Candidate bar depths per edge, in rows: 0 to height // 4, ascending."""
    steps = LETTERBOX_STEPS
    return sorted({(i * height) // (4 * steps) for i in range(steps + 1)})


def _letterbox_rows(row_peak_lit: list[int], sampled_width: int) -> tuple[int, int]:
    """(top, bottom) rows that stayed black in every frame, counted in from each edge.

    `row_peak_lit` is each row's largest count of non-black samples in one frame, out of
    `sampled_width` samples per row. A job with no lit row has no picture to find bars
    around, so it returns (0, 0).
    """
    # ceil without math: scripts/probe_truehdr.py execs this source without the imports.
    required = max(-int(-(LETTERBOX_MIN_LIT * sampled_width) // 1), 1)
    dark = [lit < required for lit in row_peak_lit]
    if all(dark):
        return 0, 0
    top = dark.index(False)
    bottom = dark[::-1].index(False)
    return top, bottom


def _percentile_code(hist: list[float], fraction: float) -> int:
    """Nearest-rank code of a code histogram: the first code whose running count reaches
    `fraction` of the total. An empty histogram gives 0."""
    total = sum(hist)
    if total <= 0:
        return 0
    rank = fraction * total
    running = 0.0
    for code, count in enumerate(hist):
        running += count
        if running >= rank:
            return code
    return len(hist) - 1


def _light_level_summary(max_code: int, percentile_code: int, row_peak_lit: list[int],
                         crop_falls: list[list[float]], sampled_width: int, nits: list[float]):
    """(MaxCLL, MaxFALL, MaxCLL p99.99, (top rows, bottom rows, height)) from the job's sums.

    `crop_falls[i][j]` is the brightest frame mean over rows [d[i], height - d[j]), with d
    from _letterbox_depths. MaxFALL takes the deepest candidate inside the detected bars.
    """
    height = len(row_peak_lit)
    if height == 0:
        return nits[max_code], 0.0, 0.0, (0, 0, 0)
    depths = _letterbox_depths(height)
    top, bottom = _letterbox_rows(row_peak_lit, sampled_width)
    i = max(k for k, depth in enumerate(depths) if depth <= top)
    j = max(k for k, depth in enumerate(depths) if depth <= bottom)
    return nits[max_code], crop_falls[i][j], nits[percentile_code], (depths[i], depths[j], height)


class _HdrLightLevels:
    """Running MaxCLL / MaxFALL of the encoded frames, kept on the GPU (no host syncs).

    Per frame it keeps the brightest code, each row's largest count of non-black samples,
    the brightest frame mean of every candidate letterbox crop, and the largest per-frame
    percentile code. The crop is chosen once, in `combine`, from the rows that stayed black
    in every frame.
    One instance per worker thread; the totals are combined after the threads finish,
    because four threads updating one tensor could lose updates.
    """

    def __init__(self, device) -> None:
        import torch

        self.table = _pq_nits_table(device)
        self.max_code = torch.zeros((), dtype=torch.int32, device=device)
        self.row_peak_lit = None  # allocated at the first frame, when its size is known

    def _allocate(self, height: int, width: int) -> None:
        import torch

        device = self.table.device
        depths = _letterbox_depths(height)
        self.sampled_width = len(range(0, width, LETTERBOX_COLUMN_STEP))
        self.starts = torch.tensor(depths, dtype=torch.int64, device=device)
        self.ends = torch.tensor([height - d for d in depths], dtype=torch.int64, device=device)
        rows = [[(height - top - bottom) * width for bottom in depths] for top in depths]
        self.areas = torch.tensor(rows, dtype=torch.float64, device=device)
        self.row_peak_lit = torch.zeros(height, dtype=torch.int64, device=device)
        self.crop_falls = torch.zeros((len(depths), len(depths)), dtype=torch.float64, device=device)
        self.percentile_code = torch.zeros((), dtype=torch.int64, device=device)

    def update(self, red, green, blue) -> None:
        """One frame's (H,W) int32 PQ code planes."""
        import torch

        brightest = torch.maximum(torch.maximum(red, green), blue)
        if self.row_peak_lit is None:
            self._allocate(*brightest.shape)
        torch.maximum(self.max_code, brightest.amax(), out=self.max_code)
        lit = (brightest[:, ::LETTERBOX_COLUMN_STEP] > LETTERBOX_BLACK_CODE).sum(dim=1)
        torch.maximum(self.row_peak_lit, lit, out=self.row_peak_lit)
        rows = self.table[brightest].sum(dim=1).double()
        csum = torch.cat([rows.new_zeros(1), rows.cumsum(0)])
        means = (csum[self.ends][None, :] - csum[self.starts][:, None]) / self.areas
        torch.maximum(self.crop_falls, means, out=self.crop_falls)
        # This frame's nearest-rank percentile code (see _percentile_code), on the GPU.
        # histc, not bincount: CUDA bincount reads input.max() back to the host every call.
        hist = torch.histc(brightest[::4, ::4].float(), bins=1024, min=-0.5, max=1023.5)
        running = hist.cumsum(0)
        code = (running < CLL_PERCENTILE * running[-1]).sum()
        torch.maximum(self.percentile_code, code, out=self.percentile_code)

    @staticmethod
    def combine(levels: list["_HdrLightLevels"]):
        """(MaxCLL, MaxFALL, MaxCLL p99.99, (top, bottom, height)) in nits across threads."""
        used = [level for level in levels if level.row_peak_lit is not None]
        if not used:
            return 0.0, 0.0, 0.0, (0, 0, 0)
        import torch

        return _light_level_summary(
            max(int(level.max_code) for level in used),
            max(int(level.percentile_code) for level in used),
            torch.stack([level.row_peak_lit for level in used]).amax(0).tolist(),
            torch.stack([level.crop_falls for level in used]).amax(0).tolist(),
            used[0].sampled_width, used[0].table.tolist(),
        )


def _write_light_levels(hdr: HdrSettings, summary, measured: bool, paths,
                        expected_sei: int) -> tuple[int, int]:
    """Patch a light-level summary into the intermediates (when measured) and log it."""
    cll, fall, p9999, (top, bottom, height) = summary
    written: tuple[int, int] | None = (hdr.max_cll, hdr.max_fall)
    source = "explicit max_cll"
    if hdr.measure_cll:
        if not measured:
            print(
                "WARNING: HDR10 light levels were not measured; the output keeps the static "
                f"placeholder MaxCLL/MaxFALL {hdr.max_cll}/{hdr.max_fall} nits."
            )
            written = None
        else:
            written = patch_cll_sei(paths, hdr, cll, fall, expected_sei)
        source = "measured" if written else "static fallback"
        written = written or (hdr.max_cll, hdr.max_fall)
    if top or bottom:
        area = f"MaxFALL excludes letterbox rows {top} top / {bottom} bottom of {height}"
    else:
        area = "MaxFALL over the full frame (no letterbox found)"
    print(
        f"HDR10 light levels: measured MaxCLL/MaxFALL {cll:.1f}/{fall:.1f} nits; "
        f"written {written[0]}/{written[1]} ({source}); MaxCLL p99.99 {p9999:.1f} nits; "
        f"{area}."
    )
    return written


def _signal_light_levels(hdr: HdrSettings, levels: list[_HdrLightLevels], paths,
                         expected_sei: int) -> tuple[int, int]:
    """Combine the measured MaxCLL/MaxFALL, patch them into the intermediates, log both.

    Runs after every frame is encoded and before the final remux. With an explicit max_cll
    the stream already carries those values and nothing is patched. All segments get the
    same whole-job values. Returns the (MaxCLL, MaxFALL) the stream now carries, which the
    Matroska output repeats in its track header.
    """
    summary = _HdrLightLevels.combine(levels)
    measured = summary[3][2] > 0  # at least one slot saw a frame
    return _write_light_levels(hdr, summary, measured, paths, expected_sei)


def _hdr10_to_p010(packed, levels: "_HdrLightLevels | None" = None):
    """TrueHDR output -> P010 for NVENC: BT.2020 non-constant luminance, limited range.

    `packed` is (H,W) uint32 RGB10A2 holding full-range 10-bit PQ codes in BT.2020
    primaries (black = 0, white = the luminance setting). 4:2:0 chroma is sited top-left
    (chroma_sample_loc_type 2, signalled in the VUI): a [1,2,1]/4 filter in both axes,
    centred on the even rows and columns, edges replicated. The filter is built from
    slices and adds rather than conv2d, so the result cannot depend on a cuDNN algorithm
    choice and stays byte-identical run to run.
    """
    import torch
    import torch.nn.functional as F

    # int32 planes throughout: an int64 stack of a 4K frame alone was ~200 MB of traffic.
    words = packed.view(torch.int32)
    codes = [(words >> shift) & 0x3FF for shift in (0, 10, 20)]
    if levels is not None:
        levels.update(*codes)
    r, g, b = (plane.to(torch.float32).div_(1023.0) for plane in codes)
    y = 0.2627 * r + 0.6780 * g + 0.0593 * b
    cb = (b - y) / 1.8814
    cr = (r - y) / 1.4746

    height, width = y.shape
    chroma = F.pad(torch.stack([cb, cr]).unsqueeze(0), (1, 1, 1, 1), mode="replicate")[0]
    across = chroma[:, :, 0:width:2] + 2 * chroma[:, :, 1:width + 1:2] + chroma[:, :, 2:width + 2:2]
    sited = (across[:, 0:height:2] + 2 * across[:, 1:height + 1:2] + across[:, 2:height + 2:2]) / 16

    y10 = (64.0 + 876.0 * y).round().clamp(0, 1023)
    c10 = (512.0 + 896.0 * sited).round().clamp(0, 1023)
    # torch has no uint16 left-shift on CUDA, so scale by 64 (<<6) in int32 and cast last.
    out = torch.empty((height * 3 // 2, width), dtype=torch.int32, device=packed.device)
    out[:height] = y10.to(torch.int32)
    uv = out[height:].view(height // 2, width // 2, 2)
    uv[..., 0] = c10[0].to(torch.int32)
    uv[..., 1] = c10[1].to(torch.int32)
    return (out * 64).to(torch.uint16)
