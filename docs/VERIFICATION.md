# Verification Protocol, Probe Scripts, and Template Reuse

Static checks are not evidence that this service works: importing `modal_app` validates decorator arguments and nothing else (the app imported cleanly while VSR was 100% broken). Always verify GPU, web-tier, or image changes on a bench deploy (`MODAL_APP_NAME=rtx-bench-<x>`), never over production `rtx-media-upscaler`.

Contents:
- [Verification protocol](#verification-protocol)
- [Hardware probes and the scripts directory](#hardware-probes-and-the-scripts-directory)
- [Direct worker round-trip without proxy tokens](#direct-worker-round-trip-without-proxy-tokens)
- [Reusing this repo as a Modal template](#reusing-this-repo-as-a-modal-template)

## Verification protocol

A change is verified only when every applicable step passes:

1. **Repo gate:** `uvx ruff check --select F,E9 . && uv lock --check` and the CPU unit tests (`uv run --frozen pytest tests/`) pass.
2. **Deploy:** `MODAL_APP_NAME=rtx-bench-<x> modal deploy modal_app.py` succeeds (deploy `rtx-media-upscaler` only after the bench verification passes).
3. **Image round-trip:** returns correctly scaled output.
4. **Video round-trip:** returns correct dimensions, exact frame count (`ffprobe -count_frames` against source, not memory; 301 on the reference clip), intact audio, and worker log `Selected video encoder: hevc_nvenc` (never `libx264`).
5. **Stream metadata & repeatability:** `ffprobe` reports `Main 10` / `yuv420p10le`, `bt709` for **all three** of `color_space`, `color_primaries`, and `color_transfer` (`unknown` on any is a bug), and `level=153` (5.1) for outputs up to 4096x2176 (above that the driver picks the level, e.g. 6.0 or 6.2 at 8K; [VIDEO-PIPELINE.md](VIDEO-PIPELINE.md#traps-in-the-video-path)). Two back-to-back runs in **one warm container** (inside the 120 s scale-down window, since different host drivers produce slightly different bytes) produce identical byte size (a ~2.4x jump means level/ceiling setup broke).
6. **Pixel inspection (mandatory):** Steps 4-5 all passed while the GPU encoder emitted visibly corrupt video. Run both checks:
   - **No flat frames:** decode every frame small (`-vf scale=320:180 -f rawvideo -pix_fmt gray`) and count frames with per-frame std > 1. Compare against the source measured identically (real content has black frames).
   - **No striping:** mean absolute Laplacian of a 512 px mid-clip crop extracted with `-pix_fmt rgb24` (without it, ffmpeg writes 16-bit PNGs from 10-bit). Should match source (~1-3 on reference clip); ~190 means alternating-column striping (P010 walked as 8-bit).
   - **Segmented seams:** run both checks on the first frame of every segment and the frame before it (a high Laplacian on a seam is fine when it matches unsegmented output, since seams sit on keyframes).
7. **Throughput & path log (`Video done: ...`):**
   - `gpu-encoder=yes` (absent means piped encoder ran, a silent downgrade).
   - Under 30 s: ~36 fps warm at default 1080p->4K; `nvdec=in-process` for progressive, `nvdec=yes` (+ WARNING) for interlace-flagged input.
   - 30 s or more: `sessions=S, segments=N` (`S = min(NVENC_SESSIONS, N)`), warm `setup` ~3 s (`effects 0.0s`; cold first job pays ~10-14 s NGX init), `encode` ~70-80 fps, `nvdec=yes` (piped) unless NVDEC cannot decode (`nvdec=no` + WARNING).
8. **Logs clean:** `modal app logs <app>` has no unexpected warnings or tracebacks. Intermittent `NVENC CreateEncoder returned error 8 ... retrying` is expected; `WARNING: NVENC rejected explicit HEVC level` after 5 retries is not. Scope to worker: `modal function logs '<app>/UpscaleWorker.*' --tail 200` (SDK >= 1.6.0) or `modal app logs <app> --function-call fc-...`.
9. **Auth:** `/health` returns HTTP 401 without proxy-auth headers.
10. **Any change near HDR (`truehdr=on`):** run both short (single-session) and >=30 s (segmented) HDR jobs and check:
    - `ffprobe`: `bt2020nc` / `bt2020` / `smpte2084`, `chroma_location=topleft`, `Main 10`, level 153 up to 4096x2176 (as step 5), plus `colr` (`nclx`) box in mp4.
    - `ffprobe -skip_frame nokey -show_frames` lists both "Mastering display metadata" and "Content light level metadata" on **every** keyframe, seams included.
    - Step 6 pixel checks on tone-mapped frames (`zscale=t=linear,tonemap=hable,zscale=p=709:t=709:m=709`).
    - `HDR10 light levels:` log line present. Single-session fps within a few percent of SDR; segmented HDR encode measured 14-18% below SDR on 580/610 hosts ([HDR-AND-CONTAINERS.md](HDR-AND-CONTAINERS.md#hdr10-output-truehdr-and-10-bit-sources)), so compare it with that baseline.
    - Also run a 10-bit SDR source and a mixed-size sequence in one container (image, SDR 4K, HDR 4K, SDR 1620p, 10-bit, HDR 4K) to expose error-8 regressions.
11. **Any change near remux or Matroska (`container=mkv`):** run SDR and HDR, short and >=30 s, plus a source with extra audio, subtitles, chapters, and non-zero `start_time`:
    - `mkvmerge -J`: video colour fields set (plus HDR mastering display and light levels); all source audio and subtitle tracks present.
    - `ffprobe`: both HDR stream side-data entries present; audio start matches mp4 output; video packet count equals source frame count.
    - Worker log shows `Matroska muxer: mkvmerge v...` and no `WARNING: the Matroska output`.
    - Same job with `container=mp4` still passes steps 4-6.
12. **Any change near frame generation (`frame_generation`):** run it short and >=30 s, SDR and TrueHDR, and check:
    - `ffprobe`: frame rate exactly twice the source, video frame count twice the source, duration equal to the same job without frame generation.
    - Level 153 at 2160p60; HDR10 SEI on every keyframe, seams included.
    - Two runs in one warm container are byte-identical, and the same job without the field is unchanged.

## Hardware probes and the scripts directory

For GPU/SDK questions (library load, encoder support, preset throughput, stream sync), write a small throwaway `modal run` script that probes real hardware. Every video-path finding came from a probe contradicting SDK docs. Keep probes **standalone** (own image, no `import modal_app`: importing `modal_app` requires `add_local_python_source` and fails confusingly without it).

| Script | Use it when |
|---|---|
| `compare_frames.py`, `preprocess_sweep.py` | Judging VSR quality / preprocess modes (`--variants label=path`). |
| `probe_gpu_encoder.py` | Comparing encoded size and mean quantization parameter (QP) for `CreateEncoder` options, one encoder per fresh container. |
| `probe_gpu_pipeline.py` | Re-testing NVDEC decoder and rate control on real content. |
| `probe_nvdec.py` | Re-testing decoder classes after a PyNvVideoCodec upgrade (e.g. `ThreadedDecoder`). |
| `probe_nvdec_rgb.py` | Re-testing NVDEC `OutputColorType.RGB` and its surface layout. |
| `probe_p010_encode.py` | Investigating corrupt GPU-encoder output (striping, stale/flat frames). |
| `verify_roundtrip.py` | Running a deployed worker warm on a Volume-staged job without proxy tokens (`MODAL_APP_NAME` picks a bench deploy; flags for quality, preprocess, scale, `--truehdr`, `--container`, `--frame-generation`, strengths). |
| `probe_nvdec_interlace.py` | Re-testing whether in-process NVDEC still deinterlaces interlace-flagged PsF input. |
| `probe_stages.py` | Per-stage timing: VSR, encode per preset, serial vs overlapped, N NVENC sessions (one encoder per container). |
| `probe_parallel_encode.py` | Multi-session NVENC scaling, stream schemes (`:hash` exact P010 checksums), segment joins, error-8 rates, segmented prototype (`PROBE_VFX=0.1.0.1` tests old wheel). |
| `probe_truehdr.py` | TrueHDR & RGB10A2 API, statelessness, planar and packed 4-thread hashes, size limits, `_hdr10_to_p010` vs float64, SEI/remux, 10-bit decode/preprocess (passes `modal_app` helpers via `inspect`). |
| `probe_frame_generation.py` | Video Frame Generation API and RGB10A2 input, model quality by decimation, order against VSR, four-thread hashes, shot changes (`--cases api,quality,order,threads,shots`). |
| `probe_encoder_quality.py` | Encoder settings vs lossless reference scored locally with VMAF 4K (one encoder per container). |

`probe_gpu_encoder.py` uses PyNvVideoCodec 3.0.0 and restores the worker's 100 Mbps ceiling and one-second buffer before encoding. Its mean QP includes packets emitted when the encoder flushes. On the synthetic 4K clip, the P4 baseline at CQ 18 measured 11.78 mean QP, and CQ 32 measured 25.08.

Run the TrueHDR thread checks on the staged clip:

```bash
.venv/bin/modal run scripts/probe_truehdr.py --cases threads,packed
```

`threads` uses separate floating-point RGB planes. `packed` passes RGB10A2 from VSR to TrueHDR.
Select `packed` explicitly with `--cases` to run it.
Each case compares 60 P010 encoder-input hashes per thread across four threads against its own single-thread reference.
The command fails if a threaded run is incomplete, its hashes differ, or output alpha bits are invalid.
An unknown case also makes the command fail.

## Direct worker round-trip without proxy tokens

Stage input on the Volume and invoke `UpscaleWorker` directly (bypasses the web tier):

```bash
modal volume put rtx-upscaler-jobs <file> /<job-id>/input.mkv
.venv/bin/python -c 'import modal; modal.Cls.from_name("rtx-bench-<x>", "UpscaleWorker")().run.remote(job_id="<job-id>")'
```

## Reusing this repo as a Modal template

- **Keep:** CPU web / GPU worker split, async job-queue endpoints, Volume-backed file handoff (unmounted on web tier), `requires_proxy_auth=True`, `@modal.enter()` warming, client submit-and-poll loop, verification protocol, GPU-resident data path, and standalone hardware probes.
- **Replace:** `UpscaleWorker._upscale_*` and `nvvfx` specifics. Drop `DRIVER_VERSION` / `libnvidia-ngx.so.1` unless using NGX. Keep `FFMPEG_URL` only for video jobs, re-verifying NVENC against the current host driver.
- **Rename:** `app = modal.App("rtx-media-upscaler")` and the `rtx-upscaler-jobs` Volume so the new service does not collide in the same Modal workspace.
