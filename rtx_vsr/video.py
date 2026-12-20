import contextlib
import queue
import subprocess
import threading
import time
from pathlib import Path

from rtx_vsr.codecs import (
    _ffmpeg_decode_command,
    _ffmpeg_encode_command,
    _is_hdr_source,
    _nvdec_can_decode,
    _plan_segments,
    _probe_decode_hints,
    _probe_video_metadata,
    _put_until_stopped,
    _stop_reader,
)
from rtx_vsr.config import (
    GPU_ENCODER,
    FrameGenerationRequestError,
    MAX_HDR_OUTPUT_PIXELS,
    NVENC_SESSIONS,
    OUTPUT_CONTAINERS,
    _batch_size_for_output,
    plan_dimensions,
)
from rtx_vsr.containers import _identify_matroska_source, _mux_matroska
from rtx_vsr.hdr import HdrRequestError, HdrSettings


class _VideoMixin:
    def _upscale_video(  # noqa: PLR0915 -- E1.10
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
        import numpy as np

        gpu_path = GPU_ENCODER and self.encoder == "hevc_nvenc"
        if frame_generation and not gpu_path:
            # Fail before any GPU work rather than hand back the source frame rate.
            raise FrameGenerationRequestError(
                "Frame generation request: it needs the GPU encoder path "
                f"(encoder={self.encoder}, MODAL_GPU_ENCODER={int(GPU_ENCODER)}); the piped "
                "fallback keeps the source frame rate."
            )
        if hdr is not None:
            # Fail before any GPU work rather than hand back SDR, or HDR made from HDR.
            if not gpu_path:
                raise HdrRequestError(
                    "HDR10 request: TrueHDR output needs the GPU encoder path "
                    f"(encoder={self.encoder}, MODAL_GPU_ENCODER={int(GPU_ENCODER)}); the piped "
                    "fallback writes SDR only."
                )
            hints = _probe_decode_hints(input_path.as_posix())
            if _is_hdr_source(hints):
                raise HdrRequestError(
                    f"HDR10 request: the source is already HDR (color_transfer="
                    f"{hints.get('color_transfer')}); TrueHDR converts SDR sources only."
                )
            in_width, in_height, _ = _probe_video_metadata(input_path.as_posix())
            plan = plan_dimensions(in_width, in_height, resize_type, scale, width, height,
                                   keep_aspect_ratio)
            if plan.output_width * plan.output_height > MAX_HDR_OUTPUT_PIXELS:
                raise HdrRequestError(
                    f"HDR10 request: output {plan.output_width}x{plan.output_height} is above "
                    f"the largest size TrueHDR was verified at ({MAX_HDR_OUTPUT_PIXELS} pixels)."
                )
        if container == "mkv":
            # Fail before any GPU work if mkvmerge cannot read the source.
            _identify_matroska_source(input_path.as_posix())
        if gpu_path:
            segments = _plan_segments(input_path.as_posix(), NVENC_SESSIONS)
            if segments is not None:
                return self._upscale_video_segmented(
                    input_path, output_dir, stem, segments, resize_type, scale, width,
                    height, quality, keep_aspect_ratio, preprocess, scratch_dir, hdr,
                    container, strength, preprocess_strength, frame_generation,
                )
            return self._upscale_video_gpu(
                input_path, output_dir, stem, resize_type, scale, width, height,
                quality, keep_aspect_ratio, preprocess, scratch_dir, hdr,
                container, strength, preprocess_strength, frame_generation,
            )

        output_name = f"{stem}_upscaled.{container}"
        output_path = output_dir / output_name
        scratch_dir = scratch_dir or output_dir
        # For mkv the piped encoder writes a video-only local intermediate, and mkvmerge
        # adds the source's other tracks.
        encode_path = scratch_dir / "piped-video.mp4" if container == "mkv" else output_path
        stderr_path = scratch_dir / "ffmpeg.log"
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

        command = _ffmpeg_encode_command(
            encoder=self.encoder,
            output_width=plan.output_width,
            output_height=plan.output_height,
            fps=fps,
            audio_source_path=None if container == "mkv" else input_path.as_posix(),
            output_path=encode_path.as_posix(),
            tune=getattr(self, "encoder_tune", None),
            refs=getattr(self, "encoder_refs", False),
        )
        batch_limit = _batch_size_for_output(plan.output_width, plan.output_height)
        frame_bytes = in_width * in_height * 3

        use_nvdec = _nvdec_can_decode(input_path.as_posix())
        if not use_nvdec:
            print(
                "WARNING: NVDEC cannot decode this input (unsupported codec or pixel "
                "format); falling back to CPU decoding, which is slower."
            )

        stderr_handle = open(stderr_path, "wb")
        decode_log_handle = open(decode_log_path, "wb")
        encoder_proc = subprocess.Popen(command, stdin=subprocess.PIPE, stderr=stderr_handle)
        decoder_proc = subprocess.Popen(
            _ffmpeg_decode_command(input_path.as_posix(), use_nvdec),
            stdout=subprocess.PIPE,
            stderr=decode_log_handle,
        )

        # Decode, inference and encode each run at roughly 20 fps at 4K, so they only pay
        # for themselves once if they run at the same time. A reader thread keeps the
        # decoder busy and a writer thread keeps NVENC busy; the main thread does nothing
        # but CUDA work, which it must own exclusively.
        frame_queue: queue.Queue = queue.Queue(maxsize=max(8, 3 * batch_limit))
        write_queue: queue.Queue = queue.Queue(maxsize=max(8, 3 * batch_limit))
        writer_errors: list[Exception] = []
        stop_reading = threading.Event()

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

        def _write_frames() -> None:
            failed = False
            while True:
                item = write_queue.get()
                if item is None:
                    break
                if failed:
                    # Keep draining so the producer never blocks on a full queue; the
                    # encoder's exit code carries the real error.
                    continue
                try:
                    encoder_proc.stdin.write(item)
                except BrokenPipeError:
                    failed = True
                except Exception as exc:
                    writer_errors.append(exc)
                    failed = True

        reader = threading.Thread(target=_read_frames, daemon=True)
        writer = threading.Thread(target=_write_frames, daemon=True)
        reader.start()
        writer.start()

        frame_count = 0
        decode_seconds = 0.0
        infer_seconds = 0.0
        encode_seconds = 0.0
        started = time.perf_counter()
        rgb_batch: list = []

        def _flush(sr, pre) -> None:
            nonlocal infer_seconds, encode_seconds
            if not rgb_batch:
                return
            infer_start = time.perf_counter()
            upscaled = self._upscale_rgb_batch(sr, rgb_batch, plan, pre)
            infer_seconds += time.perf_counter() - infer_start
            encode_start = time.perf_counter()
            for upscaled_rgb in upscaled:
                write_queue.put(upscaled_rgb.tobytes())
            encode_seconds += time.perf_counter() - encode_start
            rgb_batch.clear()

        try:
            sr = self._super_res(quality, plan.sr_width, plan.sr_height, strength=strength)
            pre = self._preprocess_effect(preprocess, in_width, in_height,
                                          strength=preprocess_strength)
            while True:
                decode_start = time.perf_counter()
                item = frame_queue.get()
                decode_seconds += time.perf_counter() - decode_start
                if isinstance(item, Exception):
                    raise RuntimeError("Video decoding failed.") from item
                if item is None:
                    _flush(sr, pre)
                    break
                rgb_batch.append(np.frombuffer(item, dtype=np.uint8).reshape(in_height, in_width, 3))
                frame_count += 1
                if len(rgb_batch) >= batch_limit:
                    _flush(sr, pre)
        except BrokenPipeError:
            pass
        finally:
            with contextlib.suppress(Exception):
                decoder_proc.stdout.close()
            _stop_reader(reader, frame_queue, stop_reading)
            decoder_proc.wait()
            write_queue.put(None)
            writer.join()
            encoder_proc.stdin.close()
            stderr_handle.close()
            decode_log_handle.close()

        if writer_errors:
            raise RuntimeError("Writing frames to the encoder failed.") from writer_errors[0]

        return_code = encoder_proc.wait()
        if return_code != 0:
            stderr_tail = stderr_path.read_bytes()[-2000:].decode("utf-8", errors="replace")
            raise RuntimeError(
                f"ffmpeg encode failed (encoder={self.encoder}, code={return_code}): {stderr_tail}"
            )
        if frame_count == 0:
            decode_tail = decode_log_path.read_bytes()[-2000:].decode("utf-8", errors="replace")
            raise ValueError(f"Uploaded video has no decodable frames. {decode_tail}")
        if container == "mkv":
            _mux_matroska(encode_path, input_path, output_path, None)
            encode_path.unlink(missing_ok=True)

        elapsed = max(time.perf_counter() - started, 1e-6)
        print(
            f"Video done: {frame_count} frames in {elapsed:.1f}s = {frame_count / elapsed:.1f} fps "
            f"(decode-wait {100 * decode_seconds / elapsed:.0f}%, "
            f"infer {100 * infer_seconds / elapsed:.0f}%, "
            f"encode-backpressure {100 * encode_seconds / elapsed:.0f}%; "
            f"nvdec={'yes' if use_nvdec else 'no'}, batch={batch_limit})"
        )

        stderr_path.unlink(missing_ok=True)
        decode_log_path.unlink(missing_ok=True)
        return output_name, OUTPUT_CONTAINERS[container]
