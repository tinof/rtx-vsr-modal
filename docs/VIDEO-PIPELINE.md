# Video Pipeline Reference

Deep reference for the GPU-resident video path in `rtx_vsr/` (`video.py`, `video_gpu.py`, `video_segmented.py`, `codecs.py`). Read this before modifying `_upscale_video*`, encoder/decoder setup, segmented workers, or env knobs. Measured benchmark history lives in [PERF-HISTORY.md](PERF-HISTORY.md).

Contents:
- [Pipeline overview and encoder quality point](#pipeline-overview-and-encoder-quality-point)
- [Traps in the video path](#traps-in-the-video-path)
- [Frame generation](#frame-generation-frame_generation)
- [Parallel sessions on segments](#parallel-sessions-on-segments)
- [Settled decisions](#settled-decisions)
- [Env knobs and bench deploys](#env-knobs-and-bench-deploys)
- [Input concurrency blockers](#input-concurrency-blockers)

## Pipeline overview and encoder quality point

NVDEC -> VSR -> NVENC runs from CUDA memory with no host round-trip for 4K output frames. `MODAL_GPU_ENCODER` and `MODAL_GPU_DECODER` both default to `1`.

**The encoder is the binding stage, not inference** (probed 2026-10-03, RTX PRO 6000 Blackwell Server Edition): VSR `run()` is 3.5 ms/frame, VSR + integrity + P010 is 4.4 ms, and one NVENC session at default settings encodes 4K at 38.5 fps on its own. The whole pipeline runs at the encoder-only rate; overlapping VSR with encode on another stream measured no faster. Single-session throughput is ~36 fps warm end to end (1080p->4K, `HIGHBITRATE_ULTRA`, defaults), byte-identical across runs.

Inputs of **30 s or more** (`MODAL_SEGMENTED_MIN_SECONDS`) take `_upscale_video_segmented`: four NVENC sessions, one per engine, on keyframe-aligned segments. Warm: ~75 fps end to end on a 10-min clip (encode phase ~83), ~55 fps on the 61 s sample where fixed costs (four encoders 3-9 s, join ~4 s) weigh more. Mean VMAF is unchanged (91.27 vs 91.25 against lossless). Shorter inputs keep the single-session path, including in-process NVDEC.

The encoder quality point (since 2026-10-03, chosen by VMAF against a lossless encode of the same VSR frames) is NVEncC-equivalent `--qvbr 20 --preset p5 --tune uhq --tier high --level 5.1 --max-bitrate 100000 --multipass 2pass-full --aq --aq-strength 10 --aq-temporal --bframes 5 --lookahead 32`, Main 10. It lives in the `NVENC_*` constants in `rtx_vsr/config.py`, read by both encode paths so the piped fallback stays comparable. CQ 20 measured 78 Mbps on the 61 s Night Manager Blu-ray sample.

## Traps in the video path

- **`torch.cuda.synchronize()` before `Encode()` is mandatory.** NVENC reads the input surface from the encoder ASIC, which takes no part in CUDA stream ordering, so it can start reading before the kernels filling that surface have run. Removing the sync returns alternating-column striping and flat grey frames (post-mortem in [PERF-HISTORY.md](PERF-HISTORY.md)). Refined 2026-10-04: the encoder's input copy runs on the stream PyNvVideoCodec registers with NVENC (`nvEncSetIOCudaStreams`). Our `__dlpack__` patch drops the consumer stream that would order that copy after our kernels. With ordering made explicit (the `sz` design in `scripts/probe_parallel_encode.py`), no host sync was needed and output stayed byte-identical; in the current code the sync is still mandatory.
- **PyNvVideoCodec silently drops unknown kwargs** into a `map<string,string>` with no validation, so a typo costs quality and raises nothing:
  - Quality key is **`cq`** (NVENC `targetQuality`), not `qp`.
  - Tuning values are **`uhq`** and **`high_quality`** (not `ultra_high_quality` / `hq`); anything else falls through to `UNDEFINED` and surfaces as error 8.
  - `temporalaq` enables on *any* non-empty string, even `"0"`; `""` leaves it unset.
  - `numrefl0/1` force reference-list sizes (NVEncC `--multiref-l0/l1`), not NVEncC's `--ref` (DPB size); the GPU path leaves them to the driver.
- **`cq` silently caps bitrate unless the ceiling is restored.** PyNvVideoCodec zeroes `maxBitRate` whenever `cq` is set (`NvEncoderClInterface.cpp`, after parsing `maxbitrate`, so passing it does not help). The driver then applies its own VBR ceiling (~20 Mbps at Level 5.0, ~32 at 5.1, ~48 at 6.0), and grainy 4K hits it (CQ 18 and CQ 24 produced the same size). `_upscale_video_gpu` restores the ceiling with `GetEncodeReconfigureParams()` + `Reconfigure()` **before** `GetSequenceParams()` (the HRD values live in the VPS/SPS stored by the muxer). Verify with `trace_headers`: `bit_rate_value_minus1 = 1562499` (100 Mbps) and `cpb_size_value_minus1 = 6249999` (100 Mbit, a 1 s buffer).
- **Mean QP in worker logs.** The GPU image uses PyNvVideoCodec 3.0.0. Both the single-encoder and segmented paths average the encoder's per-frame quantization parameter (QP), including packets emitted when the encoder flushes. The segmented path gives each frame equal weight across encoder sessions. If the valid sample count differs from the frame count, the log prints `mean QP unavailable` with both counts.
- **Keep the VBV buffer at 1 s.** With 1.6x the ceiling (160 Mbit), an encoder created at a different resolution than the previous job in the same warm container failed `nvEncInitializeEncoder` with error 8 (4K after 8K and 8K after 4K, reproducible), while each size passed on a fresh container. The 1 s buffer fixed 4K, 1620p, and 8K in both orders. Any change to level, ceiling, or buffer must re-run a mixed-size sequence in one container (e.g. 2x, 4x, 2x, 1.5x, 2x), not just one job.
- **Explicit level + P5+fullres stays fragile after a size change; the code falls back.** After an image job or size switch (e.g. 1620p->4K), `CreateEncoder` intermittently fails with error 8 when a prior VSR effect or encoder left state at a different size. Two mitigations in `_upscale_video_gpu`: load the job's VSR effect *before* `CreateEncoder`, and retry without explicit level after retries fail, logging `WARNING: NVENC rejected explicit HEVC level` (in 16 mixed jobs the fallback fired 4 times, yielding level 5.0/6.0 with the same 100 Mbps ceiling and file size). Always test image->video and size switches before deploying encoder changes.
- **Always set the HEVC level.** With `level` unset the driver chose 5.0 or 6.0 per session for identical input, causing a 2.4x file-size swing. `MODAL_NVENC_LEVEL` defaults to `5.1` for outputs up to 4096x2176; above that `_hevc_level()` leaves level to the driver (6.0/6.2 at 8K; with the ceiling restored, size stays identical).
- **Patch `torch.Tensor.__dlpack__`, do not wrap the tensor in a shim.** PyNvVideoCodec calls `__dlpack__(stream)` positionally and torch 2.13 expects it as a keyword arg. A shim object causes "incorrect usage of CPU input buffer".
- **`MAX_BATCH = 1`.** `batch=1` measured 56.0 fps vs `batch=2`'s 53.2 (larger batches stall the encoder waiting on inference) and pins the batch for the cross-stream DLPack race. Do not raise it without reading the post-mortem.
- **`ThreadedDecoder` is unusable in PyNvVideoCodec 2.2.0 and 2.2.3**: it drains after exactly one frame in every probed configuration (2.2.3 only added Windows ARM64 and bumped bundled libavformat FFmpeg 8.1.2 -> 9.0.1). Use the low-level `CreateDemuxer` + `CreateDecoder` pair.
- **`.clone()` the decoder output too.** The decoder recycles its surfaces on the next `Decode()`; an uncloned view's mean changed under it.
- **`outputColorType=OutputColorType.RGB`** returns HWC uint8 for 8-bit input and full-range HWC uint16 for Main 10 on PyNvVideoCodec 3. Normalize by 255 or 65535 according to the tensor dtype. NVDEC converts on GPU using the bitstream's `matrix_coefficients`. Do not hand-roll BT.709 math. `torch.from_dlpack` works directly here; the positional-`__dlpack__` patch is encoder-side only.
- **Gate in-process NVDEC on `_nvdec_can_decode()`** so unsupported inputs fall back to the piped decoder instead of failing mid-stream.
- **Interlace-flagged input must not use the in-process decoder.** `NvDecoder` picks `cudaVideoDeinterlaceMode_Adaptive` for any non-progressive sequence with no Python kwarg to disable it. On a BBC Blu-ray (PsF: 25p, MBAFF, `field_order=tt`), it rewrote odd rows (7.8% of odd-row pixels changed by >6 levels) and removed 32% of vertical detail before VSR. `_upscale_video_gpu` routes `field_order` `tt`/`bb`/`tb`/`bt` to the piped ffmpeg NVDEC decoder, which weaves. Re-test with `scripts/probe_nvdec_interlace.py`. Truly interlaced 50i/60i would need `bwdif` ahead of VSR (not handled).
- **Piped decoder swscale flags are load-bearing.** `_ffmpeg_decode_command` passes `in_color_matrix` (BT.709 for untagged HD, matching NVDEC), `in_range`, and `flags=bicubic+accurate_rnd+full_chroma_int`: the default LUT conversion sits ~1.6 luma levels dark. It also needs `-fps_mode passthrough` or rawvideo duplicates frames across timestamp gaps (306 frames from a 304-frame cut).
- **In-process NVDEC's RGB path truncates instead of rounding** (`ColorSpace.cu` `YuvToRgbForPixel`, about -0.43 luma levels). Known and unfixed (requires a rebuilt wheel).
- **torch has no uint16 left-shift on CUDA**, so `_rgb_to_p010` scales by 64 in int32 and casts last (BT.709 limited-range, verified at max channel error 3/255 on decode round-trip).
- **The muxer needs `encoder.GetSequenceParams()` as extradata**, or the mp4 has no usable sample entry. `FFmpegMuxer` + `SetUniformPtsIncrement` also rebuilds display-order PTS, preventing tail-frame loss from B-frame reordering.
- **Color tagging needs `setparams` in `-vf`.** Raw RGB has no color metadata, so swscale defaults to bt601 while players read HD as bt709. Output options `-colorspace`/`-color_primaries`/`-color_trc` alone leave primaries and transfer `unknown`.
- **Verifying an encoder kwarg requires one encoder session per process.** With multiple `CreateEncoder` calls in one process, every session after the first returned a byte-identical size regardless of changes. Use **real content** (on synthetic noise `cq` measured inverted).

## Frame generation (`frame_generation`)

Optional, GPU encoder paths only; the piped fallback refuses the job. `_FrameGenerator` (`rtx_vsr/frame_generation.py`) emits each source frame followed by the frame generated between it and the next one.

- **Runs at source size, before preprocess, VSR and TrueHDR.** Generating first and then running VSR scored 28.74 dB against 28.67 for VSR first and generating at 4K (HIGH, 2026-12-20).
- **The last frame is emitted twice**, so the output has exactly twice the source frames and the same duration.
- **Segments decode one lookahead frame**, the next segment's keyframe, to generate the frame before it; `drop_lookahead()` then discards it so the next segment encodes it.
- **Muxer clock is exact at the doubled rate.** `_frame_clock` uses a time base of at least 10 kHz that is a multiple of the doubled numerator, instead of rounding to 90 kHz ticks.
- **The encoder gets `fps`** (`CreateEncoder(fps="60")` changes only the SPS timing fields). Without frame generation the session keeps its old 30 fps assumption.
- **HEVC level rises to 5.2** when the doubled rate passes the level 5.1 sample rate (4K above 64 fps); beyond 5.2 the driver picks. Jobs without frame generation keep the level they had.
- The generated frame gets `.clone()` after `from_dlpack` and an integrity check against the darker of its two inputs.

## Parallel sessions on segments

Triggered for inputs >= `MODAL_SEGMENTED_MIN_SECONDS` (30 s). `_plan_segments` cuts at source keyframes into a multiple of `NVENC_SESSIONS` segments of up to `SEGMENT_SECONDS`. Worker threads from a persistent pool (each keeps its VSR effect across jobs) take segments *i, i+N, ...*, one NVENC session each, muxing to local-disk mp4s that ffmpeg's concat demuxer joins in the final remux.

- **Static assignment, not a work queue.** A session's rate control carries across its segments; static assignment kept four warm runs byte-identical.
- **One continuous session per worker, `FORCEIDR` at each segment start.** Packets route to the segment muxer by input index (`timestamp = m_frameNum`, never reset), finalized when complete. `EndEncode()` per segment cost 15%.
- **Device-wide `torch.cuda.synchronize()`, not per-thread streams.** Per-thread stream syncs were 19% faster and **striped** every output.
- **`nvvfx` ignores `stream_ptr` for its own copies** (0.1.0.1 and 0.2.0.0, probed 2026-10-04). `run()` runs its input transfer and `get_output()` on the legacy default stream regardless of `stream_ptr`. On a non-blocking stream, frame *i*'s P010 equalled frame *i-1* and four threads disagreed on ~20% of frames while looking visually plausible. Only cross-thread byte comparison and exact P010 checksums caught it.
  - Any future stream scheme must treat `run()` as legacy-stream work: join it to the worker stream with events and `record_stream` the input onto the legacy stream.
  - Blocking streams also fix it, at ~15% cost.
  - The ~100 fps concurrent-VSR variants were corrupt output, not headroom.
- **Hold each P010 surface until the next device-wide sync.** `Encode()` returns before its `cuMemcpy2DAsync` (on PyNvVideoCodec's non-blocking stream) finishes reading. Dropping the tensor immediately returns memory to torch's allocator so another thread can overwrite it. Both encode paths hold the surface.
- **Every session must emit byte-identical `GetSequenceParams()`.** `FFmpegMuxer` strips inline VPS/SPS/PPS from IDR packets so the joined file has one hvcC. `_create_hevc_encoders` enforces this; with explicit level, sessions always matched.
- **`CreateEncoder` error 8 is intermittent** (3-5 in 30 at level 5.1, in any state). The shared factory makes up to six attempts (five logged retries) before the no-level fallback.
- **Segment decode uses piped ffmpeg decode plus seek and trim:**
  - Input `-ss` 1 s before the keyframe, relative to container `start_time` (absolute pts lost 254 of 1526 frames on MPEG-TS).
  - `-copyts` and `trim` in the stream time base; `-map 0:v:0` (matching keyframe scan).
  - `-enc_time_base:v demux -stats_enc_pre` logs exact delivered pts; `_SegmentDecoder.finish()` fails unless the first frame matches the segment's keyframe.
  - Verified frame-exact (framemd5) on mkv, mp4, ts, m2ts, and two full episodes. Interlace-flagged input weaves as before; prefetching keeps `decode-wait` at 0-1%.
- **One segmented job per container** (`_segment_job_lock`) to avoid pool deadlock.
- **Run-to-run identity holds per host driver.** Outputs on 580, 610.57.04, and 620.70.06 hosts differed across drivers; on 620.70.06, a 14 s clip produced identical 52,814,419 bytes across four containers. Compare sizes within one warm container.

## Settled decisions

All measured; details in [PERF-HISTORY.md](PERF-HISTORY.md). Do not re-derive without reading the history first.

- **GPU: keep `RTX-PRO-6000`.** Only Modal GPU with 9th-gen NVENC (4 engines). H100/H200/A100/B200/B300 have zero NVENC engines. L40S delivers 56% of throughput for 72% of cost.
- **`cpu=6` is the default** (measured faster than `cpu=12`; re-measure before lowering below 6).
- **Throughput lever is NVENC preset and session count, not inference.** VSR is 3.5 ms/frame; one NVENC session is the bound (P4+qres 65 fps, P5+fullres+UHQ 38.5, P6 27.5). Four sessions give 2.3x encode-only / ~2x end to end at P5+UHQ (each UHQ session slows to ~26 fps under 4x load; 4x P5+HQ hits 210 fps). PyNvVideoCodec 2.2.x lacks `splitEncodeMode`. Single-encoder VSR overlap and batching do not pay.
- **RTX 4070 comparison is settled.** StaxRip/NVEncC on 4070 hits 71.7 fps at P5+HQ vs 68.1 fps per session here (clock 1912 vs 2093 MHz). Per session they match; PRO 6000's advantage is four engines.
- **`decode-wait` lies when decode is inline.** Inline NVDEC reported `decode-wait 50%` while running ~1675 fps standalone; a reader thread fixed attribution (`1%`) without changing throughput. Keep the thread.
- **NVEncC cannot run VSR on Linux:** `ENABLE_NVVFX`/`ENABLE_NVSDKNGX` are hardcoded to 0 outside WIN32. Do not retry `--vpp-resize algo=ngx-vsr`.
- **NVIDIA Maxine VFX SDK** likely uses the same model (modes 0-19, BGRA/RGBA GPU buffers) without driver-side NGX; it is the fallback if `libnvidia-ngx.so.1` ever breaks (pin driver/SDK pair if adopted).

## Env knobs and bench deploys

Env vars read by `rtx_vsr/config.py` (`modal_app.py` reads only `MODAL_APP_NAME`):
- `MODAL_NVENC_*`: `PRESET`, `MULTIPASS`, `TUNING`, `CQ`, `LEVEL`, `MAX_MBPS`, `AQ_STRENGTH`, `BFRAMES`, `REFS`, `SFE` (`REFS` and `SFE` affect only the piped ffmpeg encoder).
- Runtime/scaling: `MODAL_GPU_ENCODER`, `MODAL_GPU_DECODER`, `MODAL_APP_NAME`, `MODAL_GPU`, `MODAL_WORKER_CPU`, `MODAL_WORKER_CONCURRENCY`, `MODAL_WORKER_MAX_CONTAINERS`.
- Segmentation: `MODAL_NVENC_SESSIONS` (4; 1 keeps bounded memory on one session), `MODAL_SEGMENT_SECONDS` (30), `MODAL_SEGMENTED_MIN_SECONDS` (30).

**Every knob must be baked into the image via `.env({...})`.** They are re-read at container import where the deploying shell's env does not exist; adding a constant without `.env({...})` silently measures the default. Confirm from the startup log line `Selected video encoder: ...`.

Bench-deploy rules:
- Always deploy beside production: `MODAL_APP_NAME=rtx-bench-<x> MODAL_GPU=<gpu> modal deploy modal_app.py`, then `modal app stop rtx-bench-<x> -y`.
- Set `MODAL_WORKER_MAX_CONTAINERS=1` when benchmarking so autoscaling does not hide container packing effects.
- Compare **warm containers only** (run a clip 3-4 times in one container; ignore run 1). Compute **cost per frame**, not just fps.

## Input concurrency blockers

`MODAL_WORKER_CONCURRENCY > 1` is **NOT safe yet** despite ~33% `encode-backpressure` idle time:

1. **Fixed:** `_sr_cache` is keyed by `(thread, role)` because `Run()` is not reentrant and reuses its internal DLPack buffer.
2. **Still blocking:** `jobs_volume.reload()` re-materializes the mount and wipes uncommitted files of in-flight jobs (observed as `FileNotFoundError: /jobs/<id>/ffmpeg.log`). Video intermediates and ffmpeg logs moved to local `scratch_dir`, but input and final output still sit on the Volume mount.

Segmented jobs also serialize on `_segment_job_lock`. `run()` currently only reloads when it is the sole in-flight job. Before raising concurrency above 1, move all job scratch (including input and final output staging) off the Volume to container-local disk, copying only the finished file back.
