# CLAUDE.md: RTX Media Upscaler on Modal

Modal service (`modal_app.py`, the `rtx_vsr/` package, `modal_client.py`) exposing NVIDIA RTX Video Super Resolution and TrueHDR as an authenticated HTTP job queue. `AGENTS.md` symlinks here.

**API contract (breaking if changed):** ComfyUI-origin resize-type handling, quality mapping, dimension alignment (multiples of 8), and `MAX_PIXELS = 1024 * 1024 * 16` batching are this service's public contract. So are the HTTP endpoints in README "HTTP API" (`/upscale` with `file` or `upload_id`, the `/uploads` parts with `PART_SIZE` in `rtx_vsr/uploads.py`, `/status`, `/result?keep=true`, `DELETE /result`): the stremio-subtitles add-on and its `upscale-dv` Modal app call them. Call out any change explicitly.

## Reference docs (read on demand)

| When you are touching... | Read |
|---|---|
| Setup, HTTP API, CLI usage | [README.md](README.md) |
| `_upscale_video*`, NVENC/NVDEC, segmented workers, env knobs, concurrency | [docs/VIDEO-PIPELINE.md](docs/VIDEO-PIPELINE.md) |
| Quality/preprocess modes, TrueHDR / HDR10 / 10-bit, `container=mkv`, `strength` | [docs/HDR-AND-CONTAINERS.md](docs/HDR-AND-CONTAINERS.md) |
| Deploying, verifying changes, `scripts/` probes, reusing as a Modal template | [docs/VERIFICATION.md](docs/VERIFICATION.md) |
| Benchmarks, GPU choice, encoder presets, post-mortems (read before re-testing) | [docs/PERF-HISTORY.md](docs/PERF-HISTORY.md) |
| Branching, PR gates, review tiers, size limits | [.claude/workflow.md](.claude/workflow.md) |

## Commands

```bash
# Repo gate (syntax, undefined names, lockfile)
uvx ruff check --select F,E9 . && uv lock --check

# Local import check + pure helper testing (no GPU; validates decorator args only)
.venv/bin/python -c "import modal_app"

# Bench deploy and teardown (never deploy unverified changes over production)
MODAL_APP_NAME=rtx-bench-<x> modal deploy modal_app.py
modal app stop rtx-bench-<x> -y

# Inspect worker logs
modal function logs 'rtx-media-upscaler/UpscaleWorker.*' --tail 200
modal app logs rtx-media-upscaler --function-call fc-<id>
```

Static checks are **not** verification: `modal_app.py` imported cleanly while VSR was 100% broken. Any GPU, web-tier, or image change requires a bench deploy and the checklist in [docs/VERIFICATION.md](docs/VERIFICATION.md) (including pixel inspection).

## Skills and MCP tools

Use these project-installed tools in Antigravity CLI and Claude Code instead of guessing platform or CUDA behavior:

- **`modal` skill** (`.agents/skills/modal/`, `.claude/skills/modal/`): Load before changing Modal decorators, `Image` builds, `Volume` I/O, secrets, concurrency, or CLI commands. Check its bundled `references/`, `modal <cmd> --help`, and `modal changelog --since <version>` rather than relying on stale SDK memory.
- **`nsight-systems` skill** (`.agents/skills/nsight-systems/`, `.claude/skills/nsight-systems/`): Load when profiling GPU timelines with `nsys` or analyzing `.nsys-rep` reports (CUDA stream syncs, VSR/TrueHDR/NVENC overlap, stalls, FPS drops). Follow its sequential workflow (`locate_nsys.sh` -> `nsys docs` -> `survey` -> `recipe` -> `query`). This dev host has no local GPU or `nsys`: capture `.nsys-rep` inside a standalone Modal GPU probe (write it to the Volume) and analyze where `nsys` is available.
- **`nvidia-cuda-docs` MCP (`search_cuda_docs`)** (`.agents/plugins/nvidia-nsight/mcp_config.json` for Antigravity CLI, `.mcp.json` for Claude Code): Use specific natural-language queries naming the API/library/problem (e.g. `"CUDA stream synchronization with cuMemcpy2DAsync and legacy default stream"`) for authoritative CUDA Toolkit, CUDA runtime/driver, streams/events, DLPack interop, cuDNN, and Blackwell (`sm_120`) docs.
  - **Boundary:** `search_cuda_docs` covers CUDA Toolkit libraries, *not* `nvvfx`, `PyNvVideoCodec`, or NVENC/NGX driver quirks. For those, probe real hardware with a standalone `modal run` script (own image, no `import modal_app`; see [docs/VERIFICATION.md](docs/VERIFICATION.md)).

## Architecture and Modal invariants

- **CPU web tier vs GPU worker:** `api` is a CPU-only ASGI function (`@modal.concurrent`, slim image); `UpscaleWorker` is `@app.cls()` owning the GPU (no `@modal.concurrent`: let Modal scale containers horizontally and do not add locks to serialize inputs).
- **Async job queue:** Modal HTTP endpoints time out at **150 s** regardless of `timeout=3600`. `POST` calls `.spawn()` and returns `call_id`; `GET /result/{call_id}` returns 202 while pending.
- **Volume handoff (critical):** Web tier must **not** mount the Volume (under `@modal.concurrent`, `reload()` fails with "volume busy" or drops concurrent uploads). Use `batch_upload.aio()`, `read_file.aio()`, and `remove_file.aio()`. Only `UpscaleWorker` mounts the Volume and calls `reload()`/`commit()`. A parts upload is joined by the CPU function `run_from_upload` through the Volume API, never in the web tier.
- **Modal SDK rules:** Always use `.aio()` inside async functions. Keep `requires_proxy_auth=True` on any GPU-spending endpoint. Warm CUDA, models, and probes in `@modal.enter()`. Pin container deps in `modal_app.py` (separate from client-only `pyproject.toml`/`requirements.txt`). Never let a fallback degrade silently (`print` a warning naming cause and fix).
- **Env knobs:** Every `MODAL_*` knob read at import time must also be baked into the image's `.env({...})` block or deploys silently measure defaults.

## Hard constraints (do not change casually)

Image pins (`DRIVER_VERSION`, `FFMPEG_URL`, `MKVTOOLNIX_VERSION`, GPU, torch) live in `modal_app.py`; constants, quality sets and env knobs in `rtx_vsr/config.py`; pipeline logic in the other `rtx_vsr/` modules.

1. **`libnvidia-ngx.so.1` (`DRIVER_VERSION`):** `nvidia-vfx` `dlopen`s the driver-side NGX library, which Modal does not inject. Without it, `NvVFX_Load` fails with code `-12` on every GPU type (not GPU-specific). Modal's fleet is mixed (image pins `580.95.05`; hosts run `610.57.04` and `620.70.06` where VSR and TrueHDR load cleanly, so the startup mismatch WARNING alone is not a failure).
2. **`FFMPEG_URL` + `FFMPEG_SHA256`:** Pin a month-end BtbN `n8.1` release (`autobuild-YYYY-MM-DD-*`), never `latest` or `master-latest`. Newer Video Codec SDK builds reject older host drivers, causing NVENC init failure and a silent ~10x slower CPU `libx264` fallback.
3. **GPU and torch coupling:** Keep `RTX-PRO-6000` (only Modal GPU with 9th-gen NVENC, 4 engines; A100/H100/H200/B200/B300 have zero NVENC engines). Blackwell is `sm_120`, requiring `torch==2.13.0`.
4. **VSR 15360 px limit, DLPack `.clone()`, and `_check_frame_integrity`:** At 16384x16384, VSR collapses the blue channel to 0; keep the hybrid bicubic resize path above 15360 px. `nvvfx` (VSR, preprocess, TrueHDR) and NVDEC reuse internal DLPack buffers, so **always `.clone()`** immediately after `torch.from_dlpack()`. Never remove `_check_frame_integrity`, the hybrid path, or `.clone()`.
5. **Quality modes (`UPSCALE_QUALITIES` vs `SAME_RES_QUALITIES`):** Default is `HIGHBITRATE_ULTRA` (19), not `ULTRA` (4). Web tier validates roles via frozensets without importing `nvvfx`. `STREAMING_MEDIUM`/`STREAMING_ULTRA` remain rejected until probed. Rank DEBLUR by static-patch temporal flicker, not still-frame sharpness. Details in [docs/HDR-AND-CONTAINERS.md](docs/HDR-AND-CONTAINERS.md).
6. **HDR10 (`truehdr`) and 10-bit sources:** Always run VSR *before* TrueHDR (inverting overshoots bright edges to ~3200 nits). Max `8192x4320`; warm up TrueHDR at output size before `CreateEncoder`; insert MDCV/CLL SEI in Python and patch measured MaxCLL/MaxFALL only in local intermediates before remux. 10-bit SDR decodes via piped ffmpeg as `x2bgr10le`. Details in [docs/HDR-AND-CONTAINERS.md](docs/HDR-AND-CONTAINERS.md).
7. **Matroska (`container=mkv`) and `strength`:** Second mux via pinned `MKVTOOLNIX_VERSION` (v104; Debian v74 silently drops `mov_text`), passing explicit `_mkv_colour_args` and `--sync` for non-zero Matroska `start_time`. Count MPEG-TS streams with `ffprobe -of json` (never `-of csv`). Details in [docs/HDR-AND-CONTAINERS.md](docs/HDR-AND-CONTAINERS.md).

## Critical video-path guardrails

Read [docs/VIDEO-PIPELINE.md](docs/VIDEO-PIPELINE.md) before editing `_upscale_video*`, encoder/decoder setup, or segmented workers. Non-negotiable invariants:

- **Synchronization & buffer lifetime:** Keep `torch.cuda.synchronize()` before `Encode()` (removing causes alternating-column striping and flat grey frames) and hold each P010 tensor until the next device-wide sync. `nvvfx` ignores `stream_ptr` and runs copies on the legacy default stream, so per-thread streams corrupt ~20% of frames silently.
- **NVENC quirks:** PyNvVideoCodec drops unknown kwargs silently (use `cq`, `uhq`/`high_quality`, `temporalaq=""` to disable). Setting `cq` zeroes `maxBitRate`, so `_upscale_video_gpu` must `Reconfigure()` 100 Mbps and a **1 s VBV buffer** before `GetSequenceParams()`. Always set explicit HEVC level (`5.1` up to 4K) with error-8 retries, and load VSR/TrueHDR at output size *before* `CreateEncoder`.
- **DLPack, batching, and decoding:** Patch `torch.Tensor.__dlpack__` directly (a wrapper shim triggers a CPU-buffer error). Keep `MAX_BATCH = 1`. Never use `ThreadedDecoder` (drains after 1 frame in 2.2.0/2.2.3). Route interlace-flagged (`tt`/`bb`/`tb`/`bt`) inputs to piped ffmpeg decode (in-process NVDEC destructively deinterlaces PsF).
- **Concurrency:** `MODAL_WORKER_CONCURRENCY > 1` is **not safe yet**: `jobs_volume.reload()` wipes mounted input/output files of in-flight jobs.
- **Settled:** Keep `RTX-PRO-6000` and `cpu=6`; encoder preset/sessions are the throughput lever (not VSR inference or batching); NVEncC cannot run VSR on Linux. Read [docs/PERF-HISTORY.md](docs/PERF-HISTORY.md) before re-benchmarking.
