import contextlib
import queue
import subprocess
import threading
import time
from pathlib import Path

from rtx_vsr.codecs import (
    INTERLACED_FIELD_ORDERS,
    _create_hevc_encoders,
    _EncoderStats,
    _ffmpeg_decode_command,
    _frame_clock,
    _is_ten_bit_sdr,
    _nvdec_can_decode,
    _probe_decode_hints,
    _probe_video_metadata,
    _put_until_stopped,
    _stop_reader,
)
from rtx_vsr.config import (
    FRAME_MULTIPLIER,
    GPU_DECODER,
    OUTPUT_CONTAINERS,
    _batch_size_for_output,
    plan_dimensions,
)
from rtx_vsr.containers import _remux_output
from rtx_vsr.hdr import (
    HdrSettings,
    _hdr10_to_p010,
    _HdrLightLevels,
    _rgb_to_p010,
    _signal_light_levels,
    hdr10_sei_nals,
    insert_sei_before_irap_slice,
)

class _VideoGpuMixin:
    def _upscale_video_gpu(  # noqa: PLR0915 -- E1.8
        self,
        input_path: Path,
        output_dir: Path,
        stem: str,
        resize_type: str,
        scale: float,
        width: int,
        height: int,
        quality: str,
        keep_aspect_ratio: bool = True,
        preprocess: str | None = None,
        scratch_dir: Path | None = None,
        hdr: HdrSettings | None = None,
        container: str = "mp4",
        strength: float = 1.0,
        preprocess_strength: float = 1.0,
        frame_generation: str | None = None,
    ) -> tuple[str, str]:
        """GPU-resident output path: VSR result goes to NVENC without touching the host.

        The piped path sends every 4K frame GPU->host->pipe->ffmpeg->swscale->NVENC, about
        31 MB per frame across three processes. That contention, not any single stage, is
        what caps it at 12 fps (see CLAUDE.md section 6). Here the frame stays in CUDA
        memory from VSR through colour conversion into the encoder, which is how NVEncC
        reaches ~50 fps on far weaker hardware.
        """
        import numpy as np
        import PyNvVideoCodec as nvc
        import torch

        # PyNvVideoCodec calls __dlpack__(stream) positionally; torch 2.13 wants it
        # keyword-only. Patch the signature rather than wrapping the tensor, so torch keeps
        # reporting the CUDA device (a wrapper makes the encoder see a CPU buffer).
        if not getattr(type(self), "_dlpack_patched", False):
            original_dlpack = torch.Tensor.__dlpack__
            torch.Tensor.__dlpack__ = lambda self, *a, **k: original_dlpack(self)
            type(self)._dlpack_patched = True

        output_name = f"{stem}_upscaled.{container}"
        output_path = output_dir / output_name
        # Intermediates stay on container-local disk; only the final output goes to the
        # Volume, so a failed job never commits a multi-GB partial stream.
        scratch_dir = scratch_dir or output_dir
        video_only_path = scratch_dir / f"{stem}_video.mp4"
        decode_log_path = scratch_dir / "ffmpeg-decode.log"

        in_width, in_height, fps = _probe_video_metadata(input_path.as_posix())
        plan = plan_dimensions(
            input_width=in_width,
            input_height=in_height,
            resize_type=resize_type,
            scale=scale,
            width=width,
            height=height,
            keep_aspect_ratio=keep_aspect_ratio,
        )
        batch_limit = _batch_size_for_output(plan.output_width, plan.output_height)
        hints = _probe_decode_hints(input_path.as_posix())
        ten_bit = _is_ten_bit_sdr(hints)
        frame_bytes = in_width * in_height * (4 if ten_bit else 3)

        # Only consulted if the in-process decoder below is unavailable; the warning is
        # deferred until we know we actually need the piped decoder.
        use_nvdec = _nvdec_can_decode(input_path.as_posix())

        # Load this job's VSR effect *before* creating the encoder. When the cached
        # effect from the previous job had a different output size (an image job, or a
        # 4K job before an 8K one), CreateEncoder with an explicit level at P5+fullres
        # failed nvEncInitializeEncoder with error 8 -- every video job after an image
        # job in production, 2026-10-03. Swapping the effect first avoids that state.
        sr = self._super_res(quality, plan.sr_width, plan.sr_height,
                             input_size=(in_width, in_height) if ten_bit else None,
                             strength=strength)
        pre = self._preprocess_effect(preprocess, in_width, in_height, ten_bit,
                                      preprocess_strength)
        # TrueHDR too: its warm-up run at the output size is part of the effect swap.
        thdr = self._true_hdr(hdr, plan, ten_bit) if hdr else None
        sei = hdr10_sei_nals(hdr) if hdr else b""
        levels = _HdrLightLevels("cuda") if hdr else None
        # Frame generation runs at the source size on the decoded frames; its effect is
        # loaded here with the others, before the encoder exists.
        generator = self._frame_generator(frame_generation, in_width, in_height, ten_bit)
        multiplier = FRAME_MULTIPLIER if generator else 1

        # Settings, level policy, error-8 retries and the bitrate ceiling all live in the
        # shared factory, so this path and the parallel one cannot drift apart.
        encoder = _create_hevc_encoders(
            1, plan.output_width, plan.output_height, fps * multiplier if generator else None,
        )[0]
        fps_num, fps_den, time_base, pts_increment = _frame_clock(fps, multiplier)
        muxer = nvc.FFmpegMuxer(
            video_only_path.as_posix(), nvc.MP4, "hevc",
            plan.output_width, plan.output_height, fps_num, fps_den,
            1, time_base, encoder.GetSequenceParams(),
        )
        # No source container is muxed here, so Finalize() needs the per-frame tick count
        # to rebuild display-order PTS. Without it, B-frame reordering silently drops the
        # tail frames (measured: 98 of 100).
        muxer.SetUniformPtsIncrement(pts_increment)

        # In-process NVDEC keeps decoded frames in CUDA memory, so the last host
        # round-trip disappears and the pipeline is GPU-resident end to end. Probed at
        # 1675 fps decode-only on the reference clip, i.e. free either way -- this buys
        # architecture, not throughput.
        #
        # Deliberately the low-level demuxer/decoder pair. ThreadedDecoder is unusable in
        # PyNvVideoCodec 2.2.0 (unchanged in 2.2.3): it drains after exactly one frame in every configuration
        # probed (NATIVE/RGB/RGBP, every buffer and batch size, mkv and mp4).
        # Interlace-flagged streams (field_order tt/bb, i.e. most UK/EU HD Blu-ray and
        # broadcast) make PyNvVideoCodec create its decoder in Adaptive deinterlace mode,
        # and 2.2.x exposes no kwarg to change it (re-probed on 2.2.3). On PsF content -- progressive frames in
        # an interlaced container, the usual case for drama -- that rewrites one field's
        # rows: probed on a BBC Blu-ray, 7.8% of odd-row pixels changed by >6 levels (up to
        # 31% in a frame) and 32% of vertical detail was gone before VSR saw the frame.
        # ffmpeg's NVDEC path weaves instead (lossless for PsF), so route those inputs to
        # the piped decoder. Truly interlaced (50i/60i) video would want a real
        # deinterlacer such as bwdif ahead of VSR; that is not handled here.
        field_order = hints.get("field_order", "")
        interlaced = field_order in INTERLACED_FIELD_ORDERS
        if interlaced and GPU_DECODER and use_nvdec:
            print(
                f"WARNING: input is flagged interlaced (field_order={field_order}); "
                "in-process NVDEC would apply Adaptive deinterlacing and soften vertical "
                "detail, so decoding through ffmpeg NVDEC (woven) instead."
            )
        if ten_bit and GPU_DECODER and use_nvdec:
            print(
                f"10-bit source ({hints.get('pix_fmt')}): decoding through ffmpeg NVDEC as "
                "x2bgr10le for packed RGB10A2 input to VSR."
            )
        gpu_decoder = None
        if GPU_DECODER and use_nvdec and not interlaced and not ten_bit:
            try:
                demuxer = nvc.CreateDemuxer(filename=input_path.as_posix())
                gpu_decoder = nvc.CreateDecoder(
                    gpuid=0, codec=demuxer.GetNvCodecId(), usedevicememory=1,
                    outputColorType=nvc.OutputColorType.RGB,
                )
            except Exception as exc:  # noqa: BLE001 - any failure just means fall back
                print(
                    f"WARNING: in-process NVDEC unavailable for this input ({exc}); "
                    "falling back to the piped decoder."
                )
                gpu_decoder = None

        decode_log_handle = None
        decoder_proc = None
        reader = None
        frame_queue: queue.Queue = queue.Queue(maxsize=max(8, 3 * batch_limit))
        stop_reading = threading.Event()

        if gpu_decoder is not None:
            # Decode on its own thread. This is for honest accounting and headroom, not
            # speed: inline decode reported decode-wait 50% but moving it here left the
            # wall clock identical (5.1s), so that "wait" was overlapping GPU work. The
            # clone happens on the producer side because the decoder recycles its output
            # surfaces on the next Decode() call.
            def _read_cuda_frames() -> None:
                import torch

                try:
                    for packet in demuxer:
                        for decoded in gpu_decoder.Decode(packet):
                            frame = torch.from_dlpack(decoded).clone()
                            if not _put_until_stopped(frame_queue, frame, stop_reading):
                                return
                except Exception as exc:  # surfaced on the main thread below
                    _put_until_stopped(frame_queue, exc, stop_reading)
                finally:
                    _put_until_stopped(frame_queue, None, stop_reading)

            reader = threading.Thread(target=_read_cuda_frames, daemon=True)
            reader.start()
        else:
            if not use_nvdec:
                print(
                    "WARNING: NVDEC cannot decode this input (unsupported codec or pixel "
                    "format); falling back to CPU decoding, which is slower."
                )
            decode_log_handle = open(decode_log_path, "wb")
            decoder_proc = subprocess.Popen(
                _ffmpeg_decode_command(
                    input_path.as_posix(), use_nvdec,
                    pix_fmt="x2bgr10le" if ten_bit else "rgb24",
                ),
                stdout=subprocess.PIPE,
                stderr=decode_log_handle,
            )

            def _read_frames() -> None:
                try:
                    while True:
                        buffer = decoder_proc.stdout.read(frame_bytes)
                        if not buffer or len(buffer) < frame_bytes:
                            break
                        if not _put_until_stopped(frame_queue, buffer, stop_reading):
                            return
                except Exception as exc:  # surfaced on the main thread below
                    _put_until_stopped(frame_queue, exc, stop_reading)
                finally:
                    _put_until_stopped(frame_queue, None, stop_reading)

            reader = threading.Thread(target=_read_frames, daemon=True)
            reader.start()

        frame_count = 0  # source frames decoded
        encoded = 0  # frames handed to the encoder: frame_count, or twice it
        packet_count = 0
        stats = _EncoderStats()
        decode_seconds = 0.0
        infer_seconds = 0.0
        encode_seconds = 0.0
        started = time.perf_counter()
        rgb_batch: list = []
        sei_count = 0  # SEIs actually inserted: what patch_cll_sei must find

        def _mux(packets) -> int:
            nonlocal sei_count
            count = 0
            for packet in packets or []:
                stats.record(packet)
                data = bytes(packet["data"])
                if sei:
                    # HDR10 mastering display + MaxCLL on every IRAP, as NVEncC writes them.
                    size = len(data)
                    data = insert_sei_before_irap_slice(data, sei)
                    sei_count += len(data) != size
                muxer.MuxVideoPacket(data, packet["picture_type"], packet["timestamp"])
                count += 1
            return count

        held_surface: list = [None]  # last P010 surface handed to Encode(), see _flush

        def _flush(sr, pre) -> None:
            nonlocal infer_seconds, encode_seconds, packet_count
            if not rgb_batch:
                return
            infer_start = time.perf_counter()
            upscaled = self._upscale_rgb_batch(sr, rgb_batch, plan, pre, keep_on_gpu=True,
                                               hdr=thdr)
            infer_seconds += time.perf_counter() - infer_start
            encode_start = time.perf_counter()
            for frame_rgb in upscaled:
                p010 = _hdr10_to_p010(frame_rgb, levels) if hdr else _rgb_to_p010(frame_rgb)
                # NVENC reads this surface from the encoder ASIC, which takes no part in
                # CUDA stream ordering: it can start reading before the conversion kernels
                # above have run. Without this sync it encoded half-written surfaces --
                # measured as alternating-column striping on every frame, because the
                # freed uint16 buffer was recycled for the next frame's int32 `packed`
                # tensor and int32 read as uint16 is [value, 0, value, 0, ...].
                #
                # Reproduced and fixed in scripts/probe_p010_encode.py (variants I vs N):
                # same code, sync alone turns 22 corrupt frames of 30 into 0. Holding the
                # buffer alive instead does NOT work (variants K/L/M) -- the race is
                # against the kernels filling it, not against the allocator.
                torch.cuda.synchronize()
                # Encode() copies the surface into the encoder's own buffer with
                # cuMemcpy2DAsync on a non-blocking stream PyNvVideoCodec creates, and
                # returns before that copy runs. Dropping `p010` at once would hand its
                # memory back to torch's allocator, which knows nothing of that stream:
                # the next allocation could overwrite the surface before NVENC got it.
                # The device-wide sync above also waits for the previous frame's copy,
                # so the previous surface is safe to release only now.
                held_surface[0] = None
                packet_count += _mux(encoder.Encode(p010))
                held_surface[0] = p010
            encode_seconds += time.perf_counter() - encode_start
            rgb_batch.clear()

        def _decoded_frames():
            """Yield one RGB frame at a time: CUDA tensors from NVDEC, else host arrays."""
            while True:
                item = frame_queue.get()
                if isinstance(item, Exception):
                    raise RuntimeError("Video decoding failed.") from item
                if item is None:
                    return
                if isinstance(item, bytes) and ten_bit:
                    yield np.frombuffer(item, dtype="<i4").reshape(in_height, in_width)
                elif isinstance(item, bytes):
                    yield np.frombuffer(item, dtype=np.uint8).reshape(
                        in_height, in_width, 3
                    )
                else:
                    yield item

        def _queue(ready) -> None:
            nonlocal encoded
            for item in ready:
                rgb_batch.append(item)
                encoded += 1
                if len(rgb_batch) >= batch_limit:
                    _flush(sr, pre)

        try:
            frames = _decoded_frames()
            while True:
                decode_start = time.perf_counter()
                frame = next(frames, None)
                decode_seconds += time.perf_counter() - decode_start
                if frame is None:
                    if generator:
                        _queue(generator.finish())
                    _flush(sr, pre)
                    break
                frame_count += 1
                if generator:
                    # Generation is inference: the previous frame and the new one between.
                    infer_start = time.perf_counter()
                    ready = generator.push(frame)
                    infer_seconds += time.perf_counter() - infer_start
                    _queue(ready)
                else:
                    _queue([frame])
        finally:
            if decoder_proc is not None:
                with contextlib.suppress(Exception):
                    decoder_proc.stdout.close()
            _stop_reader(reader, frame_queue, stop_reading)
            if decoder_proc is not None:
                decoder_proc.wait()
            if decode_log_handle is not None:
                decode_log_handle.close()

        packet_count += _mux(encoder.EndEncode())
        torch.cuda.synchronize()
        held_surface[0] = None
        muxer.Finalize()
        # Drop the reference so the container file is closed before ffmpeg reads it.
        muxer = None

        if frame_count == 0:
            decode_tail = ""
            if decode_log_path.exists():
                decode_tail = decode_log_path.read_bytes()[-2000:].decode(
                    "utf-8", errors="replace"
                )
            raise ValueError(f"Uploaded video has no decodable frames. {decode_tail}")
        if encoded != frame_count * multiplier:
            raise RuntimeError(
                f"Frame generation produced {encoded} frames from {frame_count} source "
                f"frames; expected {frame_count * multiplier}."
            )
        if packet_count != encoded:
            raise RuntimeError(
                f"Encoder returned {packet_count} packets for {encoded} frames; "
                "output would be missing frames."
            )
        light = None
        if levels is not None:
            # Measured MaxCLL/MaxFALL into the local intermediate, before the copy remux.
            light = _signal_light_levels(hdr, [levels], [video_only_path], sei_count)

        # Remux to attach audio and write the colour VUI (bt709, or BT.2020/PQ for HDR10).
        # NVENC does not tag colour itself, and CLAUDE.md requires all three fields to be
        # set. The input here is an mp4 with real timestamps, so unlike a raw elementary
        # stream this remux is lossless.
        _remux_output(["-i", video_only_path.as_posix()], input_path, output_path, hdr,
                      container, light, scratch_dir)
        video_only_path.unlink(missing_ok=True)
        decode_log_path.unlink(missing_ok=True)

        elapsed = max(time.perf_counter() - started, 1e-6)
        print(
            f"Video done: {encoded} frames in {elapsed:.1f}s = {encoded / elapsed:.1f} fps "
            f"(decode-wait {100 * decode_seconds / elapsed:.0f}%, "
            f"infer {100 * infer_seconds / elapsed:.0f}%, "
            f"encode {100 * encode_seconds / elapsed:.0f}%; "
            f"nvdec={'in-process' if gpu_decoder is not None else ('yes' if use_nvdec else 'no')}, "
            f"{_EncoderStats.summary([stats], encoded)}, batch={batch_limit}, gpu-encoder=yes{', 10-bit' if ten_bit else ''}"
            f"{', hdr=' + hdr.describe() if hdr else ''}"
            f"{f', frame-generation={frame_generation} ({frame_count} source frames at {fps:g} fps)' if generator else ''})"
        )
        return output_name, OUTPUT_CONTAINERS[container]
