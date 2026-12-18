import importlib

import pytest


@pytest.mark.parametrize("probe", ["probe_encoder_quality", "probe_stages", "probe_parallel_encode"])
@pytest.mark.parametrize(("dtype", "peak"), [("uint8", 255), ("uint16", 65535)])
def test_probe_normalizes_nvdec_rgb(probe, dtype, peak):
    torch = pytest.importorskip("torch")
    module = importlib.import_module(f"scripts.{probe}")
    # Dark, mid-range, and full-scale codes exercise the range as well as channel order.
    rgb = torch.tensor([[[0, peak // 2, peak]]], dtype=getattr(torch, dtype))
    expected = torch.tensor([0.0, (peak // 2) / peak, 1.0]).reshape(3, 1, 1)
    torch.testing.assert_close(module._normalized_rgb(rgb), expected)
