import resource
import shutil
import tempfile
import threading
import time
from concurrent.futures import FIRST_EXCEPTION, wait
from pathlib import Path

from rtx_vsr.codecs import (
    VideoSegment,
    _create_hevc_encoders,
    _EncoderStats,
    _frame_clock,
    _is_ten_bit_sdr,
    _nvdec_can_decode,
    _probe_decode_hints,
    _probe_video_metadata,
    _SegmentDecoder,
)
from rtx_vsr.config import (
    FRAME_MULTIPLIER,
    NVENC_SESSIONS,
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


class _VideoSegmentedMixin:
    def _upscale_video_segmented(  # noqa: PLR0915 -- E1.7
        self,
        input_path: Path,
        output_dir: Path,
        stem: str,
        segments: list[VideoSegment],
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
        """Parallel NVENC sessions over keyframe-aligned segments (see NVENC_SESSIONS).

        Each worker thread owns one VSR effect (the per-thread `_super_res` cache), one
        encoder session and its share of the segments: i, i+N, i+2N, ... in time order.
        Per segment it runs a piped ffmpeg decode (seek + trim, prefetched one segment
        ahead), VSR, P010 and Encode -- the same per-frame steps, sync included, as
        _upscale_video_gpu -- and muxes into the segment's own mp4. One session runs
        continuously across its segments: FORCEIDR starts each segment, and packets are
        routed to segment muxers by the session's input index. EndEncode() runs once,
        after the worker's last segment; flushing per segment measured 37.4 fps against
        44.0 on one worker (2026-10-04).

        With frame generation each worker also owns one generator, and every segment's
        decoder delivers the next segment's first frame as well: the frame between a
        segment's last frame and that one is generated here, so seams get the same
        in-between frame as any other pair. A segment then encodes exactly twice its
        source frames.
        """
        import numpy as np
        import PyNvVideoCodec as nvc
        import torch

        if not getattr(type(self), "_dlpack_patched", False):
            original_dlpack = torch.Tensor.__dlpack__
            torch.Tensor.__dlpack__ = lambda self, *a, **k: original_dlpack(self)
            type(self)._dlpack_patched = True

        output_name = f"{stem}_upscaled.{container}"
        output_path = output_dir / output_name
        scratch_dir = Path(tempfile.mkdtemp(prefix="segments-", dir=scratch_dir))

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
        ten_bit = _is_ten_bit_sdr(_probe_decode_hints(input_path.as_posix()))
        decode_format = "x2bgr10le" if ten_bit else "rgb24"
        frame_bytes = in_width * in_height * (4 if ten_bit else 3)
        sei = hdr10_sei_nals(hdr) if hdr else b""
        use_nvdec = _nvdec_can_decode(input_path.as_posix())
        if not use_nvdec:
            print(
                "WARNING: NVDEC cannot decode this input (unsupported codec or pixel "
                "format); falling back to CPU decoding, which is slower."
            )
        multiplier = FRAME_MULTIPLIER if frame_generation else 1
        fps_num, fps_den, time_base, pts_increment = _frame_clock(fps, multiplier)
        force_idr = int(nvc.NV_ENC_PIC_FLAGS.FORCEIDR)

        sessions = min(NVENC_SESSIONS, len(segments))
        stop = threading.Event()
        loaded = [threading.Event() for _ in range(sessions)]
        go = threading.Event()
        encoders: list = []
        segment_frames = [0] * len(segments)
        segment_paths = [scratch_dir / f"segment-{seg.index:05d}.mp4" for seg in segments]
        stage_seconds = {"decode-wait": 0.0, "infer": 0.0, "encode": 0.0}
        effect_seconds = [0.0] * sessions
        # MaxCLL/MaxFALL accumulate per worker slot and are combined after the join.
        light_levels: list = [None] * sessions
        stats = [_EncoderStats() for _ in range(sessions)]
        sei_counts = [0] * sessions  # SEIs inserted per slot, for patch_cll_sei
        stage_lock = threading.Lock()

        def worker(slot: int) -> None:  # noqa: PLR0915 -- E1.7
            decode_wait = infer_seconds = encode_seconds = 0.0
            decoders: list[_SegmentDecoder] = []
            try:
                # Per-thread effects, loaded before any encoder exists (the error-8
                # mitigation of _upscale_video_gpu, kept for the same reason).
                effect_start = time.perf_counter()
                sr = self._super_res(quality, plan.sr_width, plan.sr_height,
                                     input_size=(in_width, in_height) if ten_bit else None,
                                     strength=strength)
                pre = self._preprocess_effect(preprocess, in_width, in_height, ten_bit,
                                              preprocess_strength)
                thdr = self._true_hdr(hdr, plan, ten_bit) if hdr else None
                levels = _HdrLightLevels("cuda") if hdr else None
                generator = self._frame_generator(frame_generation, in_width, in_height,
                                                  ten_bit)
                light_levels[slot] = levels
                with stage_lock:
                    effect_seconds[slot] = time.perf_counter() - effect_start
                # The first segment is this slot's whatever the session count turns out
                # to be (segments[slot::k][0] == segments[slot]), so its ffmpeg start-up
                # can overlap encoder creation.
                first = _SegmentDecoder(
                    input_path.as_posix(), use_nvdec, segments[slot], frame_bytes, scratch_dir,
                    decode_format, lookahead=generator is not None,
                )
                decoders.append(first)
                loaded[slot].set()
                go.wait()
                if stop.is_set() or slot >= len(encoders):
                    return
                encoder = encoders[slot]
                mine = segments[slot::len(encoders)]
                # [segment, first session input index, frame count or None, muxer, packets]
                open_segments: list[list] = []
                session_frames = 0

                def route(packets) -> None:
                    for packet in packets or []:
                        stats[slot].record(packet)
                        index = packet["timestamp"]
                        entry = next(
                            (e for e in open_segments
                             if index >= e[1] and (e[2] is None or index < e[1] + e[2])),
                            None,
                        )
                        if entry is None:
                            raise RuntimeError(f"NVENC returned a packet for unknown input {index}.")
                        data = bytes(packet["data"])
                        if sei:
                            # HDR10 SEI on every IRAP, including each segment's FORCEIDR.
                            size = len(data)
                            data = insert_sei_before_irap_slice(data, sei)
                            sei_counts[slot] += len(data) != size
                        entry[3].MuxVideoPacket(data, packet["picture_type"], index - entry[1])
                        entry[4] += 1
                        if entry[2] is not None and entry[4] == entry[2]:
                            entry[3].Finalize()
                            open_segments.remove(entry)

                def start(position: int) -> _SegmentDecoder | None:
                    if position >= len(mine):
                        return None
                    decoder = _SegmentDecoder(
                        input_path.as_posix(), use_nvdec, mine[position], frame_bytes, scratch_dir,
                        decode_format, lookahead=generator is not None,
                    )
                    decoders.append(decoder)
                    return decoder

                held: list = [None]  # last P010 surface handed to Encode()
                current = first
                for position, segment in enumerate(mine):
                    following = start(position + 1)  # prefetch: overlaps ffmpeg start-up
                    muxer = nvc.FFmpegMuxer(
                        segment_paths[segment.index].as_posix(), nvc.MP4, "hevc",
                        plan.output_width, plan.output_height, fps_num, fps_den,
                        1, time_base, encoder.GetSequenceParams(),
                    )
                    # See _upscale_video_gpu: Finalize() rebuilds display-order PTS.
                    muxer.SetUniformPtsIncrement(pts_increment)
                    entry = [segment, session_frames, None, muxer, 0]
                    open_segments.append(entry)
                    frame_count = 0
                    batch: list = []

                    def flush() -> None:
                        nonlocal infer_seconds, encode_seconds, frame_count
                        if not batch:
                            return
                        infer_start = time.perf_counter()
                        upscaled = self._upscale_rgb_batch(sr, batch, plan, pre, keep_on_gpu=True,
                                                           hdr=thdr)
                        infer_seconds += time.perf_counter() - infer_start
                        encode_start = time.perf_counter()
                        for frame_rgb in upscaled:
                            p010 = (_hdr10_to_p010(frame_rgb, levels) if hdr
                                    else _rgb_to_p010(frame_rgb))
                            # The striping fix (see _upscale_video_gpu). A per-thread stream
                            # sync is NOT enough: measured striped (Laplacian 52-85) with
                            # four workers, because nvvfx does not run on our stream.
                            torch.cuda.synchronize()
                            held[0] = None  # see _upscale_video_gpu: the copy is done now
                            route(encoder.Encode(p010, force_idr) if frame_count == 0
                                  else encoder.Encode(p010))
                            held[0] = p010
                            frame_count += 1
                        encode_seconds += time.perf_counter() - encode_start
                        batch.clear()

                    def queue(ready) -> None:
                        for item in ready:
                            batch.append(item)
                            if len(batch) >= batch_limit:
                                flush()

                    frames = current.frames()
                    delivered = 0
                    while not stop.is_set():
                        wait_start = time.perf_counter()
                        buffer = next(frames, None)
                        decode_wait += time.perf_counter() - wait_start
                        if buffer is None:
                            break
                        delivered += 1
                        frame = (
                            np.frombuffer(buffer, dtype="<i4").reshape(in_height, in_width)
                            if ten_bit else
                            np.frombuffer(buffer, dtype=np.uint8).reshape(in_height, in_width, 3)
                        )
                        if generator:
                            infer_start = time.perf_counter()
                            ready = generator.push(frame)
                            infer_seconds += time.perf_counter() - infer_start
                            queue(ready)
                        else:
                            queue([frame])
                    if stop.is_set():
                        return
                    source_frames = delivered
                    if generator and current.lookahead:
                        # The last frame was the next segment's first; it is encoded there.
                        generator.drop_lookahead()
                        source_frames -= 1
                    elif generator:
                        queue(generator.finish())
                    flush()
                    current.finish(delivered)
                    if frame_count != source_frames * multiplier:
                        raise RuntimeError(
                            f"Segment {segment.index} encoded {frame_count} frames from "
                            f"{source_frames} source frames; expected "
                            f"{source_frames * multiplier}."
                        )
                    entry[2] = frame_count
                    session_frames += frame_count
                    segment_frames[segment.index] = frame_count
                    if entry[4] == frame_count:
                        muxer.Finalize()
                        open_segments.remove(entry)
                    current = following
                encode_start = time.perf_counter()
                route(encoder.EndEncode())
                torch.cuda.synchronize()
                held[0] = None
                encode_seconds += time.perf_counter() - encode_start
                if open_segments:
                    missing = [(e[0].index, e[2], e[4]) for e in open_segments]
                    raise RuntimeError(
                        f"Encoder returned too few packets (segment, frames, packets): {missing}"
                    )
            except BaseException:
                stop.set()
                raise
            finally:
                loaded[slot].set()
                for decoder in decoders:
                    decoder.close()
                with stage_lock:
                    stage_seconds["decode-wait"] += decode_wait
                    stage_seconds["infer"] += infer_seconds
                    stage_seconds["encode"] += encode_seconds

        print(
            f"Segmented encode: {len(segments)} keyframe-aligned segments across {sessions} "
            "NVENC sessions; decoding through ffmpeg"
            f"{' NVDEC' if use_nvdec else ''} (woven, seek + trim per segment)"
            f"{', as x2bgr10le (10-bit source)' if ten_bit else ''}."
        )
        with self._segment_job_lock:
            started = time.perf_counter()
            futures = [self._segment_pool.submit(worker, slot) for slot in range(sessions)]
            try:
                for event in loaded:
                    while not event.wait(timeout=0.5):
                        if any(f.done() for f in futures):
                            break
                effects_done = time.perf_counter()
                if not stop.is_set():
                    encoders.extend(
                        _create_hevc_encoders(
                            sessions, plan.output_width, plan.output_height,
                            fps * multiplier if frame_generation else None,
                        )
                    )
                setup_done = time.perf_counter()
            except BaseException:
                stop.set()
                raise
            finally:
                go.set()
                done, _ = wait(futures, return_when=FIRST_EXCEPTION)
                if any(f.exception() for f in done):
                    stop.set()
                wait(futures)
                encoders.clear()
            for future in futures:
                if future.exception() is not None:
                    raise future.exception()
            encode_done = time.perf_counter()

        frame_count = sum(segment_frames)
        if frame_count == 0:
            raise ValueError("Uploaded video has no decodable frames.")
        light = None
        if hdr:
            # Whole-job MaxCLL/MaxFALL, the same in every segment, patched into the local
            # segment files before the concat remux.
            light = _signal_light_levels(
                hdr, [level for level in light_levels if level is not None],
                [path for path in segment_paths if path.exists()], sum(sei_counts),
            )
        list_path = scratch_dir / "segments.txt"
        list_path.write_text(
            "".join(f"file '{path.as_posix()}'\n" for path in segment_paths if path.exists())
        )
        # Joins the segments without re-encoding, then the same remux as
        # _upscale_video_gpu: audio from the source and the colour VUI.
        _remux_output(["-f", "concat", "-safe", "0", "-i", list_path.as_posix()],
                      input_path, output_path, hdr, container, light, scratch_dir)
        shutil.rmtree(scratch_dir, ignore_errors=True)

        finished = time.perf_counter()
        elapsed = max(finished - started, 1e-6)
        encode_wall = max(encode_done - setup_done, 1e-6)
        worker_seconds = max(encode_wall * sessions, 1e-6)
        print(
            f"Video done: {frame_count} frames in {elapsed:.1f}s = {frame_count / elapsed:.1f} fps "
            f"(setup {setup_done - started:.1f}s [effects {max(effect_seconds):.1f}s, encoders "
            f"{setup_done - effects_done:.1f}s], encode {encode_wall:.1f}s = "
            f"{frame_count / encode_wall:.1f} fps, join {finished - encode_done:.1f}s; "
            f"sessions={sessions}, segments={len(segments)}; summed over sessions: "
            f"decode-wait {100 * stage_seconds['decode-wait'] / worker_seconds:.0f}%, "
            f"infer {100 * stage_seconds['infer'] / worker_seconds:.0f}%, "
            f"encode {100 * stage_seconds['encode'] / worker_seconds:.0f}%; "
            f"nvdec={'yes' if use_nvdec else 'no'}, batch={batch_limit}, gpu-encoder=yes"
            f"{', 10-bit' if ten_bit else ''}{', hdr=' + hdr.describe() if hdr else ''}"
            f"{f', frame-generation={frame_generation} ({frame_count // multiplier} source frames at {fps:g} fps)' if frame_generation else ''}; "
            f"{_EncoderStats.summary(stats, frame_count)}; "
            f"peak RSS {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1048576:.1f} GiB)"
        )
        return output_name, OUTPUT_CONTAINERS[container]
