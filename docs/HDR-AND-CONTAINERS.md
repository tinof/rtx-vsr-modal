# Quality Modes, HDR10 (TrueHDR), and Matroska Reference

Deep reference for VSR quality/preprocess modes, TrueHDR/10-bit video, `container=mkv`, and effect strength in `rtx_vsr/` (`config.py`, `hdr.py`, `containers.py`, `effects.py`).

Contents:
- [Quality modes and preprocess](#quality-modes-and-preprocess)
- [HDR10 output (TrueHDR) and 10-bit sources](#hdr10-output-truehdr-and-10-bit-sources)
- [Matroska output (container=mkv) and effect strength](#matroska-output-containermkv-and-effect-strength)

## Quality modes and preprocess

`nvvfx.VideoSuperRes.QualityLevel` has 19 members across four families, all probed working on `RTX-PRO-6000` / driver 580.95.05. `nvidia-vfx 0.2.0.0` adds `STREAMING_MEDIUM` (21) and `STREAMING_ULTRA` (23); they are excluded from `UPSCALE_QUALITIES` until probed and decided.

- **Resolution-changing (`quality`):** `BICUBIC`, `LOW..ULTRA` (0-4), and `HIGHBITRATE_LOW..ULTRA` (16-19). The standard family also suppresses compression artifacts, softening clean sources; `HIGHBITRATE_*` skips that for ProRes-grade input.
- **Same-resolution (`preprocess`):** `DENOISE_LOW..ULTRA` (8-11) and `DEBLUR_LOW..ULTRA` (12-15), run as a second pass at input size before upscaling.

`UPSCALE_QUALITIES` and `SAME_RES_QUALITIES` enforce this split at the web tier (HTTP 400 before GPU spend). `_normalize_quality()` validates against those frozensets rather than importing `nvvfx`, because the web tier runs on the slim CPU image without the SDK.

The preprocess pass keeps its own cached effect instance (`role="preprocess"` in `_super_res`) so the two models do not evict each other. Its output needs the same mandatory `.clone()` after `torch.from_dlpack()`.

- **Default is `HIGHBITRATE_ULTRA` (19), not `ULTRA` (4).** "High bitrate" means few compression artifacts, not high resolution. On soft, cleanly encoded broadcast archive material, standard `ULTRA` damages texture into a blotchy look; mode 19 measured ~15% more edge detail and ~8x less flat-region noise. Use standard modes only for genuinely blocky, heavily compressed encodes.
- **Check real source detail before judging output quality.** Many "1080p" broadcast files are already-upscaled SD masters. Downscale a frame to 540p and back: if mean abs diff < 1/255, there is no real detail for VSR to recover and results will match Lanczos at any setting.
- **DEBLUR behaves counter-intuitively (both measured):**
  1. **Non-monotonic intensity:** `DEBLUR_LOW`/`MEDIUM` yield *more* apparent detail than `HIGH`/`ULTRA` (upper rungs regularise more despite the docs).
  2. **Rank by temporal flicker, not still-frame sharpness:** `DEBLUR_ULTRA` adds ~50% detail for +5% static-patch frame-to-frame flicker; `DEBLUR_LOW` scores best on stills and flickers most (+22%). Always measure temporal flicker (mean abs diff between consecutive frames in a static patch) alongside `detail_vs_noise` in `scripts/preprocess_sweep.py`.

## HDR10 output (TrueHDR) and 10-bit sources

`truehdr` turns SDR video into HDR10 via `nvvfx.TrueHDR` in `nvidia-vfx 0.2.1.0`. Defaults mirror StaxRip/NVEncC (`--vpp-ngx-truehdr contrast=102,saturation=102,middlegray=46,maxluminance=680`, `--master-display`, `--max-cll`). Use `scripts/probe_truehdr.py` to check the GPU path.

- **Filter order: VSR first, then TrueHDR at output size.** VSR on TrueHDR's PQ output overshot bright edges from code 720 to 900 (~650 to 3200 nits). Never move TrueHDR ahead of VSR to save pixels.
- **I/O and buffer lifecycle:**
  - TrueHDR takes packed `(H, W)` uint32 RGB10A2 from VSR on 10-bit jobs that reach the output size without an extra resize pass.
  - The worker restores opaque alpha (3) on the packed input before TrueHDR.
  - For 8-bit sources and hybrid resizing (a separate resize pass after VSR), TrueHDR takes `(3, H, W)` float RGB in `[0, 1]`.
  - Output: `(H, W)` uint32 RGB10A2 (R in bits 0-9, alpha 3), full-range 10-bit PQ in BT.2020 primaries (0 = black, white ≈ `maxluminance` nits).
  - Reuses an internal DLPack buffer: `.clone()` is mandatory.
- **Warm-up sizing:** TrueHDR sizes itself on the first `run()`. `_true_hdr()` warms the effect at the output size and input encoding before `CreateEncoder` to satisfy the error-8 rule.
- **Threading and output limit.** With `nvidia-vfx 0.2.0.0`, forward and backward runs matched. Four threads with separate effects, the legacy stream, and device-wide synchronization matched a single-thread reference on every P010 hash. The output limit is `8192x4320` (`MAX_HDR_OUTPUT_PIXELS`).
- **Performance and size:**
  - TrueHDR ~1 ms/4K frame; `_hdr10_to_p010` 1.2 ms including MaxCLL accumulation (1.7 ms with int64 planes; keep int32). The letterbox crop grid and the per-frame percentile on a 1/16-subsampled code histogram (F6.2) add about 10 small kernels per frame, with no cost that one run of each could separate from noise (PERF-HISTORY.md "Letterbox-aware MaxFALL on a GPU").
  - Single session: runs at SDR speed (34-37 fps, encoder-bound).
  - Segmented on 580/610 hosts (2026-10): encode phase 14-18% slower (55-63 vs 67-72 fps) because each thread's device-wide sync waits on every thread's extra work. Keep per-frame HDR checks subsampled (integrity stats use 1/16). On a 620.70.06 host (2026-11-25), a 66-min episode ran HDR encode at 85.0 fps (81.4 end to end) and warm 42 s clips at 69-77 fps (no same-day SDR baseline on 620).
  - PQ packs SDR-range content into fewer codes (Y std 64 vs 88), so CQ 20 HDR files were ~28% smaller than SDR (19.6 vs 27.1 MB for 60 frames) with lower round-trip error than SDR.
- **`_hdr10_to_p010`:** BT.2020 NCL (`Kr=0.2627`, `Kb=0.0593`, `/1.8814`, `/1.4746`), limited range, real top-left 4:2:0 siting (`[1,2,1]/4` on both axes, centred on even rows/cols) built from slices and adds (not `conv2d`, avoiding cuDNN nondeterminism), within +-1 code of float64. We signal and sample `chromaloc=2`.
- **Colour signalling (`_remux_color_args()`):** `hevc_metadata` writes 9/16/9, limited range, and `chroma_sample_loc_type=2` into SPS; HDR also passes the four ffmpeg output colour options so the mp4 gets a `colr` (`nclx`) box. SDR args remain unchanged.
- **In-band HDR10 SEI in Python:** PyNvVideoCodec 2.2.3 has no kwarg for mastering display, CLL, or VUI colour/chroma location (`colorspace` sets no presence flags). `hdr10_sei_nals()` builds prefix-SEI NAL units MDCV (137) and CLL (144) with emulation prevention (byte-identical to libx265 defaults; min luminance 1 is `00 00 00 01`). `insert_sei_before_irap_slice()` inserts them before the first slice of every IRAP packet (NAL 16-21), after NVENC's picture-timing SEI, covering gop-250 IDRs and every segment's `FORCEIDR`. `FFmpegMuxer` strips only VPS/SPS/PPS; concat + `hevc_metadata` keep SEI. Copy remux does not write mp4 `mdcv`/`clli` boxes (neither does NVEncC).
- **Per-job MaxCLL/MaxFALL (`HdrSettings.measure_cll`):** measured per job unless `max_cll` is explicitly passed.
  - Encode writes a placeholder (`maxluminance`, `min(300, maxluminance)`) so a refused patch still leaves valid values.
  - Before final remux, `patch_cll_sei()` overwrites the 4 CLL payload bytes in the **local** intermediates (video-only mp4 or every segment mp4, never on the Volume); `-c:v copy` remux/concat preserves them.
  - Replacement must keep the same escaped NAL length: values round up, clamp to `1..65535` with `MaxFALL <= MaxCLL`, and if emulation prevention would alter length (`MaxCLL % 256 == 0` with `MaxFALL <= 3`), `MaxCLL` nudges up by 1 nit.
  - Count check: every file is scanned first; match count must equal the SEIs `insert_sei_before_irap_slice` inserted. Otherwise nothing is written, `WARNING: HDR10 MaxCLL/MaxFALL not patched` is logged, and the placeholder stays.
  - Letterbox bars are left out of MaxFALL. The row rule is `hdr-analyze`'s (`hdr_analyzer_mvp/src/crop.rs`): a row is picture when at least 10% of its pixels sampled every 10th column are non-black, above 1% of the signal (PQ code 11, about 0.003 nits, on max(R,G,B)). Here it holds job-wide: a row lit in any frame is picture, the union of every frame's crop, and bars are the rows counted in from the top and bottom edges that never were. A dark but not black picture row stays picture; if TrueHDR lifted the bars above code 10, no bars are found and MaxFALL keeps the full-frame average. Per frame the GPU keeps the brightest mean of every candidate crop (0 to H/4 rows per edge, H/512 steps); `combine` takes the deepest candidate inside the bars. A few black rows stay in, probably because VSR spreads the picture edge a few rows into the bars, so on a 2.39:1 clip with 276-row bars at 2160 the crop stopped at the 270-row candidate (MaxFALL about 0.7% low). Pillarbox is not detected. Burned-in subtitles in the bottom bar stop detection there.
  - MaxCLL stays the raw brightest pixel, the signalled value. The log also prints the largest per-frame 99.99th percentile (`CLL_PERCENTILE`, nearest rank over a 1/16 subsample of each frame, as `hdr-analyze`'s percentile peak estimator), so a short highlight still counts; TrueHDR overshoot pixels set the raw max well above it. p99.99 is never written.
  - Log line: `HDR10 light levels: measured MaxCLL/MaxFALL c/d nits; written c'/d' (measured | explicit max_cll | static fallback); MaxCLL p99.99 p nits; MaxFALL excludes letterbox rows t top / b bottom of h.` Without bars the tail reads `MaxFALL over the full frame (no letterbox found).`
  - Note: dark drama clips measured MaxFALL 30-52 nits (before F6.2, with bars counted).
- **Rejected with HTTP 400 (`HdrRequestError`):** image inputs, PQ/HLG sources, outputs above `8192x4320`, and the piped fallback (SDR-only; must never silently write SDR).
- **10-bit SDR sources:** sources with >=10-bit `pix_fmt` decode through piped ffmpeg as `x2bgr10le` (exact RGB10A2 layout for `nvvfx`; in-process NVDEC only outputs 8-bit RGB). `input_size` selects RGB10A2 and is part of the effect cache key. `x2bgr10le` reads +0.5 codes high (0.12/255) vs rgb24 (`rgb48` reads 1-1.5 codes low). `DENOISE`/`DEBLUR` in RGB10A2 drop alpha=3, so `_upscale_rgb_batch` restores it before VSR. The worker also sets alpha to 3 on the cloned VSR output before packed TrueHDR input.

## Matroska output (`container=mkv`) and effect strength

Both are optional request fields added 2026-11-25 with backward-compatible defaults (`mp4`, `1.0`).

- **`container=mkv` is a second mux, not a different encode.** `_remux_output` runs the same video-only ffmpeg copy remux (needed for SPS colour VUI; `mkvmerge` never edits SPS) to a local intermediate, then `_mux_matroska` runs `mkvmerge`: video from the intermediate, all other tracks (audio, subtitles, chapters, attachments, tags) copied from source with no re-encoding (DTS/TrueHD survive; `MP4_AUDIO_COPY_CODECS` does not apply). Pixels, frame counts, and HDR SEI match `container=mp4`.
- **Track-header colour metadata:** `mkvmerge` (v104) copies neither VUI nor HDR10 SEI into the MKV track header. `_mkv_colour_args` passes bt709 for SDR, and BT.2020/PQ + chroma siting `1,1` + mastering display + `_signal_light_levels` MaxCLL/MaxFALL for HDR.
- **Pinned `mkvmerge` (`MKVTOOLNIX_VERSION`, key verified by `MKVTOOLNIX_KEY_SHA256`):** Debian bookworm's v74 ignores mp4 timed text (`mov_text`) and silently drops it with exit 0; v104 converts it to SRT. `_mux_matroska` counts audio/subtitle tracks against the source and logs a WARNING if any are missing.
- **Timestamps by source container:** ffmpeg shifts starts to 0; `mkvmerge` normalises MPEG-TS automatically but preserves a Matroska source's non-zero `start_time`. Matroska sources with non-zero `start_time` therefore get `--sync <track>:-<start>` per track and `--chapter-sync`.
- **Filename encoding:** `mkvmerge` reads filenames in the locale charset, so it writes `matroska-output.part` and Python renames to the final upload-derived filename.
- **Validation & quirks:** sources `mkvmerge` cannot identify and `container=mkv` on images fail before GPU work (`ContainerRequestError`, 400). Use `ffprobe -of json` (top-level streams only) to count streams: `-of csv` lists MPEG-TS streams twice (once per program).
- **`strength` and `preprocess_strength`:** passed to `nvvfx.VideoSuperRes(strength=...)` only when `< 1.0`, and included in the effect cache key. Measured on a 2x still, scaling works across every family (`ULTRA` Laplacian 2.98 / 1.78 / 1.24 at 1.0 / 0.5 / 0.0 vs `BICUBIC` 1.01; `HIGHBITRATE_ULTRA` 2.40 / 1.68; `DENOISE_MEDIUM` and `DEBLUR_ULTRA` halfway back at 0.5; RGB10A2 `ULTRA` at 0.5 gave 28% smaller file and Laplacian 2.00 vs 2.24). Segmented workers each build their own effect per strength without leaking state. Noise/flicker at reduced strength has not been measured yet; measure static-patch frame diff before recommending a value.
