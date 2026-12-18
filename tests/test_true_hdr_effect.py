import sys
import threading
from types import SimpleNamespace

import pytest

from rtx_vsr.config import OutputIntegrityError, PlannedDimensions
from rtx_vsr.effects import _EffectsMixin
from rtx_vsr.hdr import RGB10A2_ALPHA, parse_hdr_settings


@pytest.fixture
def torch_cpu(monkeypatch):
    torch = pytest.importorskip("torch")
    pytest.importorskip("numpy")
    monkeypatch.setattr(torch.Tensor, "cuda", lambda tensor: tensor)
    monkeypatch.setattr(torch.cuda, "synchronize", lambda: None)

    def allocate_on_cpu(factory):
        def allocate(*args, **kwargs):
            if kwargs.get("device") == "cuda":
                kwargs["device"] = "cpu"
            return factory(*args, **kwargs)

        return allocate

    monkeypatch.setattr(torch, "full", allocate_on_cpu(torch.full))
    monkeypatch.setattr(torch, "zeros", allocate_on_cpu(torch.zeros))
    return torch


def _effect_run(output):
    return SimpleNamespace(run=lambda frame: SimpleNamespace(image=output))


@pytest.mark.parametrize(("ten_bit", "hybrid"), [(True, False), (True, True), (False, False)])
def test_true_hdr_receives_post_vsr_frame(torch_cpu, ten_bit, hybrid):
    torch = torch_cpu
    plan = PlannedDimensions(16 if hybrid else 8, 8, 8, 8)
    rgb_word = 73 | (403 << 10) | (829 << 20)
    if ten_bit:
        decoded = torch.full((4, 4), rgb_word, dtype=torch.int32)
        # A non-contiguous SDK view with missing alpha exercises both input requirements.
        vsr_output = torch.full((8, 8), rgb_word, dtype=torch.int32).T.view(torch.uint32)
    else:
        decoded = torch.full((4, 4, 3), 64, dtype=torch.uint8)
        vsr_output = torch.full((3, 8, 8), 0.25)
    hdr_words = torch.full(
        (plan.output_height, plan.output_width), rgb_word | RGB10A2_ALPHA, dtype=torch.int32,
    )
    hdr_inputs = []

    def run_hdr(frame):
        hdr_inputs.append(frame)
        return SimpleNamespace(image=hdr_words.view(torch.uint32))

    upscale = _EffectsMixin()._upscale_rgb_batch
    (result,) = upscale(
        _effect_run(vsr_output), [decoded.numpy()], plan, hdr=SimpleNamespace(run=run_hdr),
    )

    (hdr_input,) = hdr_inputs
    assert hdr_input.is_contiguous()
    if ten_bit and not hybrid:
        assert hdr_input.shape == (8, 8)
        assert hdr_input.dtype == torch.uint32
        torch.testing.assert_close(hdr_input.view(torch.int32), hdr_words)
        assert (vsr_output.view(torch.int32) == rgb_word).all()
    else:
        assert hdr_input.shape == (3, plan.output_height, plan.output_width)
        assert hdr_input.dtype == torch.float32
        channels = (73 / 1023, 403 / 1023, 829 / 1023) if hybrid else (0.25, 0.25, 0.25)
        expected = torch.tensor(channels).reshape(3, 1, 1).expand_as(hdr_input)
        torch.testing.assert_close(hdr_input, expected)
    assert result.dtype == torch.uint32
    torch.testing.assert_close(result.view(torch.int32), hdr_words)
    assert result.data_ptr() != hdr_words.data_ptr()


def test_packed_hdr_keeps_full_frame_vsr_integrity_check(torch_cpu):
    torch = torch_cpu
    rg_word = 73 | (403 << 10)
    decoded = torch.full((8, 8), rg_word | (829 << 20), dtype=torch.int32)
    decoded[::4, ::4] = rg_word  # VSR's collapsed blue is invisible on the HDR sample grid.
    vsr_words = torch.full((8, 8), rg_word, dtype=torch.int32)
    hdr_words = (vsr_words | RGB10A2_ALPHA).view(torch.uint32)

    with pytest.raises(OutputIntegrityError, match="Super-resolution output corrupt: Blue"):
        _EffectsMixin()._upscale_rgb_batch(
            _effect_run(vsr_words.view(torch.uint32)),
            [decoded.numpy()],
            PlannedDimensions(8, 8, 8, 8),
            hdr=_effect_run(hdr_words),
        )


def test_packed_hdr_keeps_alpha_integrity_check(torch_cpu):
    torch = torch_cpu
    words = torch.full((8, 8), 73 | (403 << 10) | (829 << 20), dtype=torch.int32)
    with pytest.raises(OutputIntegrityError, match="TrueHDR produced invalid RGB10A2 words"):
        _EffectsMixin()._upscale_rgb_batch(
            _effect_run(words.view(torch.uint32)),
            [words.numpy()],
            PlannedDimensions(8, 8, 8, 8),
            hdr=_effect_run(words.view(torch.uint32)),
        )


def test_true_hdr_warmup_and_cache_follow_input_encoding(torch_cpu, monkeypatch):
    torch = torch_cpu
    packed_encoding = object()

    class FakeTrueHDR:
        ImageEncoding = SimpleNamespace(RGB10A2=packed_encoding)

        def __init__(self, **options):
            self.input_encoding = options.get("input_encoding")
            self.closed = False

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()

        def close(self):
            self.closed = True

        def load(self):
            pass

        def run(self, warmup):
            self.warmup = warmup
            return SimpleNamespace(image=torch.zeros((8, 16), dtype=torch.uint32))

    monkeypatch.setitem(sys.modules, "nvvfx", SimpleNamespace(TrueHDR=FakeTrueHDR))
    worker = _EffectsMixin()
    worker._sr_lock = threading.Lock()
    worker._sr_cache = {}
    worker._sr_stacks = {}
    hdr = parse_hdr_settings("on")
    plan = PlannedDimensions(16, 8, 16, 8)
    hybrid = PlannedDimensions(16, 8, 8, 8)
    try:
        packed = worker._true_hdr(hdr, plan, ten_bit=True)
        assert packed.input_encoding is packed_encoding
        assert packed.warmup.shape == (8, 16)
        assert packed.warmup.dtype == torch.uint32
        assert (packed.warmup.view(torch.int32) == RGB10A2_ALPHA).all()
        assert worker._true_hdr(hdr, plan, ten_bit=True) is packed

        planar = worker._true_hdr(hdr, plan, ten_bit=False)
        assert packed.closed
        assert planar.input_encoding is None
        assert planar.warmup.shape == (3, 8, 16)
        assert planar.warmup.dtype == torch.float32
        assert (planar.warmup == 0).all()
        assert worker._true_hdr(hdr, hybrid, ten_bit=True) is planar
        assert worker._true_hdr(hdr, plan, ten_bit=True) is not packed
        assert planar.closed
    finally:
        worker._close_sr()


@pytest.mark.parametrize(("dtype", "peak"), [("uint8", 255), ("uint16", 65535)])
def test_nvdec_rgb_normalization(torch_cpu, dtype, peak):
    torch = torch_cpu
    codes = [peak // 4, peak // 2, peak]
    decoded = torch.tensor(codes, dtype=getattr(torch, dtype)).expand(4, 4, 3).contiguous()
    expected = torch.tensor(codes).float().div(peak).reshape(3, 1, 1)

    def run_vsr(frame):
        torch.testing.assert_close(frame, expected.expand(3, 4, 4))
        return SimpleNamespace(image=expected.expand(3, 8, 8).contiguous())

    _EffectsMixin()._upscale_rgb_batch(
        SimpleNamespace(run=run_vsr), [decoded], PlannedDimensions(8, 8, 8, 8),
        keep_on_gpu=True,
    )
