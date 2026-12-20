import contextlib
import threading
from pathlib import Path

from rtx_vsr.config import (
    OutputIntegrityError,
    PlannedDimensions,
    SAME_RES_QUALITIES,
    _check_frame_integrity,
    _integrity_stats,
    _normalize_quality,
    plan_dimensions,
)
from rtx_vsr.frame_generation import _FrameGenerator, _generate_frame
from rtx_vsr.hdr import (
    RGB10A2_ALPHA,
    HdrSettings,
    _rgb10a2_alpha_ok,
    _unpack_rgb10a2,
)


def _run_true_hdr(effect, rgb, packed=None):
    """Convert post-VSR SDR to HDR10 and return the packed frame and integrity stats."""
    import torch

    if packed is None:
        hdr_input = rgb.contiguous()
    else:
        # Restore opaque alpha on the owned VSR clone, leaving the RGB codes intact.
        hdr_input = packed.contiguous()
        words = hdr_input.view(torch.int32)
        words |= RGB10A2_ALPHA
    # TrueHDR reuses its DLPack output buffer like VSR.
    hdr_frame = torch.from_dlpack(effect.run(hdr_input).image).clone()
    if hdr_frame.shape != rgb.shape[1:]:
        raise OutputIntegrityError(
            f"TrueHDR returned {tuple(hdr_frame.shape)} for a {tuple(rgb.shape[1:])} frame."
        )
    # Check on a 1/16 subsample. Every full-frame pass costs GPU time the four
    # segment threads' device-wide syncs must wait on.
    sample = hdr_frame[::4, ::4]
    stats = _integrity_stats(
        rgb[:, ::4, ::4], _unpack_rgb10a2(sample), valid=_rgb10a2_alpha_ok(sample),
    )
    return hdr_frame, stats


def _frames_to_cuda(rgb_frames):
    """Decoded frames as one CUDA batch in the layout the effects take.

    (N,3,H,W) float32 in [0,1], or (N,H,W) uint32 RGB10A2 words for 10-bit sources.
    """
    import numpy as np
    import torch

    first = rgb_frames[0]
    if torch.is_tensor(first) and first.dtype in (torch.float32, torch.uint32):
        # Frame generation ran first and handed these over in the effect layout already.
        return torch.stack(rgb_frames, dim=0)
    if first.ndim == 2:
        # x2bgr10le words are nvvfx's RGB10A2 layout; set the alpha bits it expects
        # (swscale writes 3 already, but the effect must never see anything else).
        return (torch.from_numpy(np.stack(rgb_frames, axis=0)).cuda()
                | RGB10A2_ALPHA).view(torch.uint32)
    if torch.is_tensor(first):
        # NVDEC decoded these straight into CUDA memory, so there is nothing to upload.
        # PyNvVideoCodec 3 expands Main 10 RGB to the full uint16 range.
        rgb_max = 65535.0 if first.dtype == torch.uint16 else 255.0
        return (
            torch.stack(rgb_frames, dim=0)
            .permute(0, 3, 1, 2)
            .float()
            .div(rgb_max)
            .contiguous()
        )
    # Upload uint8 and convert on the GPU: the float conversion used to run on the
    # CPU and push 4x the bytes over PCIe. float32 x/255 is correctly rounded on
    # both, so the values are identical.
    return (
        torch.from_numpy(np.stack(rgb_frames, axis=0))
        .cuda()
        .permute(0, 3, 1, 2)
        .float()
        .div(255.0)
        .contiguous()
    )


class _EffectsMixin:
    def _close_sr(self) -> None:
        # VideoSuperRes exposes its lifecycle as a context manager, so release it that way.
        with self._sr_lock:
            stacks = list(self._sr_stacks.values())
            self._sr_stacks = {}
            self._sr_cache = {}
        for stack in stacks:
            stack.close()

    def _super_res(self, quality: str, output_width: int, output_height: int,
                   role: str = "upscale", input_size: tuple[int, int] | None = None,
                   strength: float = 1.0):
        """Reuse the loaded model when consecutive jobs share quality and output size.

        `strength` (0.0-1.0) is the SDK's effect strength and part of the cache key.

        `input_size` selects the RGB10A2 image encoding (10-bit sources, packed (H,W)
        uint32 in and out); None keeps the float RGB8 interface. The encoding is part of
        the cache key, so an 8-bit job never reuses a 10-bit effect or the reverse.
        """
        import nvvfx

        normalized_quality = _normalize_quality(quality)
        key = (normalized_quality, output_width, output_height, input_size, strength)
        cache_key = (threading.get_ident(), role)
        cached = self._sr_cache.get(cache_key)
        if cached is not None and cached[0] == key:
            return cached[1]

        # Effects are cached per role, so replacing one must not tear down the other.
        if cached is not None:
            with contextlib.suppress(Exception):
                cached[1].close()

        with self._sr_lock:
            stack = self._sr_stacks.setdefault(cache_key[0], contextlib.ExitStack())

        quality_level = getattr(nvvfx.VideoSuperRes.QualityLevel, normalized_quality)
        # The full-strength call stays exactly what it was: `strength` is passed only
        # below 1.0, so default jobs do not depend on the SDK's own default value.
        options = {} if strength == 1.0 else {"strength": strength}
        if options:
            print(f"VSR effect {normalized_quality} ({role}) at strength {strength:g}.")
        if input_size is None:
            sr = stack.enter_context(nvvfx.VideoSuperRes(quality_level, **options))
        else:
            sr = stack.enter_context(nvvfx.VideoSuperRes(
                quality_level, image_encoding=nvvfx.VideoSuperRes.ImageEncoding.RGB10A2,
                **options,
            ))
            sr.input_width, sr.input_height = input_size
        sr.output_width = output_width
        sr.output_height = output_height
        sr.load()
        self._sr_cache[cache_key] = (key, sr)
        return sr

    def _preprocess_effect(self, preprocess: str | None, input_width: int, input_height: int,
                           ten_bit: bool = False, strength: float = 1.0):
        """Optional same-resolution restoration pass applied before upscaling.

        DENOISE/DEBLUR run at the input's own size, so the effect's output dimensions
        must equal its input dimensions.
        """
        if not preprocess:
            return None
        normalized = _normalize_quality(preprocess)
        if normalized not in SAME_RES_QUALITIES:
            raise ValueError(
                f"preprocess must be a same-resolution mode {sorted(SAME_RES_QUALITIES)}, "
                f"got {preprocess}."
            )
        if not getattr(self, "_logged_preprocess", False):
            print(f"Preprocess pass active: {normalized} at {input_width}x{input_height}.")
            self._logged_preprocess = True
        return self._super_res(
            normalized, input_width, input_height, role="preprocess",
            input_size=(input_width, input_height) if ten_bit else None,
            strength=strength,
        )

    def _true_hdr(self, hdr: HdrSettings, plan: PlannedDimensions, ten_bit: bool):
        """This thread's TrueHDR effect for `hdr`, warmed up at the output size.

        Cached per thread like the VSR effects (an effect is not reentrant and reuses its
        DLPack output buffer). TrueHDR infers its size on the first run(), not at load(),
        so a warm-up run at the job's output size happens here -- before CreateEncoder,
        the same ordering that fixed error 8 after an effect changed size (see
        _upscale_video_gpu). Changes to settings, size or input encoding rebuild the
        effect. Hybrid resizing uses planar float input.
        """
        import nvvfx
        import torch

        output_width, output_height = plan.output_width, plan.output_height
        packed_input = ten_bit and not plan.is_hybrid
        key = (hdr, output_width, output_height, packed_input)
        cache_key = (threading.get_ident(), "truehdr")
        cached = self._sr_cache.get(cache_key)
        if cached is not None and cached[0] == key:
            return cached[1]
        if cached is not None:
            del self._sr_cache[cache_key]
            with contextlib.suppress(Exception):
                cached[1].close()
        with self._sr_lock:
            stack = self._sr_stacks.setdefault(cache_key[0], contextlib.ExitStack())
        options = {}
        if packed_input:
            options["input_encoding"] = nvvfx.TrueHDR.ImageEncoding.RGB10A2
        effect = stack.enter_context(nvvfx.TrueHDR(
            contrast=hdr.contrast, saturation=hdr.saturation, middle_gray=hdr.middle_gray,
            luminance=hdr.luminance, debanding_off=0 if hdr.debanding else 1,
            **options,
        ))
        effect.load()
        if packed_input:
            warm = torch.full((output_height, output_width), RGB10A2_ALPHA,
                              dtype=torch.int32, device="cuda").view(torch.uint32)
        else:
            warm = torch.zeros((3, output_height, output_width), dtype=torch.float32, device="cuda")
        warmed = torch.from_dlpack(effect.run(warm).image).clone()
        torch.cuda.synchronize()
        if tuple(warmed.shape) != (output_height, output_width):
            raise OutputIntegrityError(
                f"TrueHDR returned {tuple(warmed.shape)} for a {output_width}x{output_height} frame."
            )
        self._sr_cache[cache_key] = (key, effect)
        return effect

    def _frame_generator(self, mode: str | None, width: int, height: int, ten_bit: bool):
        """A _FrameGenerator for this job on this thread, or None when `mode` is None.

        The effect is cached per thread like the others and loaded here, before
        CreateEncoder (see _upscale_video_gpu). It runs at the source size, ahead of the
        preprocess and upscale passes: measured 0.06 dB closer to the real frame than
        generating after VSR, at a quarter of the pixels.
        """
        import nvvfx

        if mode is None:
            return None
        key = (mode, width, height, ten_bit)
        cache_key = (threading.get_ident(), "framegen")
        cached = self._sr_cache.get(cache_key)
        if cached is None or cached[0] != key:
            if cached is not None:
                del self._sr_cache[cache_key]
                with contextlib.suppress(Exception):
                    cached[1].close()
            with self._sr_lock:
                stack = self._sr_stacks.setdefault(cache_key[0], contextlib.ExitStack())
            vfg = nvvfx.VideoFrameGeneration
            options = {"image_encoding": vfg.ImageEncoding.RGB10A2} if ten_bit else {}
            effect = stack.enter_context(vfg(getattr(vfg.Mode, mode), **options))
            effect.input_width, effect.input_height = width, height
            effect.load()
            cached = (key, effect)
            self._sr_cache[cache_key] = cached
        effect = cached[1]
        return _FrameGenerator(
            lambda previous, current: _generate_frame(effect, previous, current, ten_bit),
            lambda frame: _frames_to_cuda([frame])[0],
        )

    def _upscale_rgb_batch(self, sr, rgb_frames, plan: PlannedDimensions, pre=None,
                           keep_on_gpu: bool = False, hdr=None):
        """Preprocess, VSR, integrity check and hybrid resize for a batch of frames.

        Frames are (H,W,3) uint8 host arrays, uint8 or uint16 NVDEC tensors, or
        (H,W) int32 host arrays of x2bgr10le words for 10-bit sources, which run the
        effects in RGB10A2. After frame generation they arrive in the effect layout
        already (see _frames_to_cuda). When TrueHDR follows VSR directly, it consumes
        those words with alpha set to 3. Hybrid interpolation uses the unpacked float RGB.

        Returns (H,W,3) float [0,1] CUDA tensors (keep_on_gpu) or uint8 arrays -- or,
        when `hdr` (a TrueHDR effect) is given, (H,W) uint32 RGB10A2 CUDA tensors of
        full-range BT.2020 PQ codes for _hdr10_to_p010.
        """
        import numpy as np
        import torch
        import torch.nn.functional as F

        ten_bit = rgb_frames[0].ndim == 2
        packed_hdr = hdr is not None and ten_bit and not plan.is_hybrid
        batch_cuda = _frames_to_cuda(rgb_frames)

        if plan.is_hybrid and not getattr(self, "_logged_hybrid", False):
            print(
                f"Hybrid resize active: running VSR at {plan.sr_width}x{plan.sr_height}, "
                f"resampling to requested {plan.output_width}x{plan.output_height}."
            )
            self._logged_hybrid = True

        outputs = []
        for index in range(batch_cuda.shape[0]):
            inp_frame = batch_cuda[index]
            if pre is not None:
                # Same-resolution restoration pass. The SDK reuses its DLPack buffer, so
                # this clone is as mandatory as the one below.
                inp_frame = torch.from_dlpack(pre.run(inp_frame).image).clone()
                if ten_bit:
                    # DENOISE/DEBLUR in RGB10A2 return words without alpha 3 (probed
                    # 2026-10-04); restore it before the upscale pass reads them.
                    inp_frame = (inp_frame.view(torch.int32) | RGB10A2_ALPHA).view(torch.uint32)
            dlpack_out = sr.run(inp_frame).image
            # The NVIDIA VFX SDK reuses its internal DLPack output buffer on the next call.
            # We must explicitly clone the tensor to PyTorch memory before subsequent SDK operations.
            sr_tensor = torch.from_dlpack(dlpack_out).clone()
            sr_packed = sr_tensor if packed_hdr else None
            if ten_bit:
                inp_frame = _unpack_rgb10a2(inp_frame)
                sr_tensor = _unpack_rgb10a2(sr_tensor)

            # Output integrity check (NaN/Inf and channel collapse). The numbers stay on the
            # GPU until the one read-back below, after TrueHDR has run too.
            stats = [_integrity_stats(inp_frame, sr_tensor)]
            stages = "Super-resolution"

            if plan.is_hybrid:
                out_tensor = F.interpolate(
                    sr_tensor.unsqueeze(0),
                    size=(plan.output_height, plan.output_width),
                    mode="bicubic",
                    align_corners=False,
                ).squeeze(0)
            else:
                out_tensor = sr_tensor

            # Unpacked RGB10A2 is already bounded. Keep the cloned packed VSR surface
            # for TrueHDR while using the float channels for integrity statistics.
            out_clamped = out_tensor if packed_hdr else out_tensor.clamp(0.0, 1.0)
            if hdr is not None:
                # SDR -> HDR10 at output size, after VSR: the order NVEncC uses. VSR run on
                # PQ data instead overshot highlights (code 720 -> 900, ~650 -> 3200 nits).
                hdr_frame, hdr_stats = _run_true_hdr(hdr, out_clamped, sr_packed)
                stats.append(hdr_stats)
                stages += "+TrueHDR"
            _check_frame_integrity(torch.cat(stats), plan.sr_width, plan.sr_height, stages)

            if hdr is not None:
                outputs.append(hdr_frame)
                continue
            out_clamped = out_clamped.movedim(0, -1)
            if keep_on_gpu:
                # The GPU encoder path converts to P010 on-device, so the 24.9 MB/frame
                # download that dominates the piped path never happens.
                outputs.append(out_clamped)
                continue
            output_uint8 = (out_clamped.cpu().numpy() * 255.0).round().astype(np.uint8)
            outputs.append(output_uint8)

        return outputs

    def _upscale_image(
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
        strength: float = 1.0,
        preprocess_strength: float = 1.0,
    ) -> tuple[str, str]:
        import numpy as np
        from PIL import Image

        with Image.open(input_path) as input_image:
            rgb_array = np.asarray(input_image.convert("RGB"), dtype=np.uint8)

        in_height, in_width = rgb_array.shape[:2]
        plan = plan_dimensions(
            input_width=in_width,
            input_height=in_height,
            resize_type=resize_type,
            scale=scale,
            width=width,
            height=height,
            keep_aspect_ratio=keep_aspect_ratio,
        )

        sr = self._super_res(quality, plan.sr_width, plan.sr_height, strength=strength)
        pre = self._preprocess_effect(preprocess, in_width, in_height,
                                      strength=preprocess_strength)
        output_rgb = self._upscale_rgb_batch(sr, [rgb_array], plan, pre)[0]

        output_name = f"{stem}_upscaled.png"
        Image.fromarray(output_rgb).save(output_dir / output_name, format="PNG")
        return output_name, "image/png"
