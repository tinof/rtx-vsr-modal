"""Frame generation: one generated frame between each pair of source frames.

`_FrameGenerator` only orders frames, so it runs without a GPU (tests/). The effect
itself is created and cached in `_EffectsMixin._frame_generator`.
"""

from rtx_vsr.config import _check_frame_integrity
from rtx_vsr.hdr import RGB10A2_ALPHA, _unpack_rgb10a2


def _generate_frame(effect, previous, current, ten_bit: bool):
    """The frame halfway between two frames in the effect layout, integrity-checked.

    On a shot change the effect returns a copy of one input instead of a morph (its own
    detection, on by default; probed 2026-12-20: the previous frame).
    """
    import torch

    # VideoFrameGeneration reuses its DLPack output buffer like the other effects.
    generated = torch.from_dlpack(effect.run(previous, current).image).clone()
    if generated.shape != previous.shape:
        raise RuntimeError(
            f"Frame generation returned {tuple(generated.shape)} for a "
            f"{tuple(previous.shape)} frame."
        )
    if ten_bit:
        generated = (generated.view(torch.int32) | RGB10A2_ALPHA).view(torch.uint32)
    # A 1/16 subsample, one read-back per generated frame (see _run_true_hdr). The
    # generated frame lies between its inputs, so a channel is compared with the darker
    # of the two: a fade to or from black must not look like a collapse.
    samples = [frame[..., ::4, ::4] for frame in (previous, current, generated)]
    if ten_bit:
        samples = [_unpack_rgb10a2(sample) for sample in samples]
    means = [sample.mean(dim=(-2, -1)) for sample in samples]
    stats = torch.cat([
        torch.isfinite(samples[2]).all().reshape(1).to(torch.float32),
        torch.minimum(means[0], means[1]), means[2],
    ])
    height, width = generated.shape[-2:]
    _check_frame_integrity(stats, width, height, "Frame generation")
    return generated


class _FrameGenerator:
    """Turns a stream of frames into the doubled stream, in encode order.

    `push(frame)` returns what can be encoded now: nothing for the first frame, then the
    previous frame and the frame generated between it and this one. The last frame is
    still held when the stream ends:

      * `finish()` returns it twice. Nothing follows it, so it is shown for two output
        frames and the output has exactly twice the source's frames and its duration.
      * `drop_lookahead()` discards it. A segment's decoder also delivers the next
        segment's first frame; it was pushed only to generate the frame before it, and
        the next segment encodes it.
    """

    def __init__(self, generate, prepare) -> None:
        self._generate = generate
        self._prepare = prepare
        self._previous = None

    def push(self, frame) -> list:
        current = self._prepare(frame)
        previous, self._previous = self._previous, current
        if previous is None:
            return []
        return [previous, self._generate(previous, current)]

    def finish(self) -> list:
        previous, self._previous = self._previous, None
        return [] if previous is None else [previous, previous]

    def drop_lookahead(self) -> None:
        self._previous = None
