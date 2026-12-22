from __future__ import annotations

import random

from PIL import Image
import pytest

from stella_builder import visual_diff as vd


def test_alpha_edges_and_hidden_rgb() -> None:
    a = Image.new("RGBA", (64, 64), (255, 255, 255, 0))
    b = Image.new("RGBA", a.size, (255, 255, 255, 1))
    m, _ = vd.compute_visual_diff_metrics(a, b, build_heatmap=False)
    assert m.max_abs_diff == 1 and vd.is_reencode_noise(m)
    b.paste((0, 0, 0, 255), (0, 0, 16, 16))
    m, _ = vd.compute_visual_diff_metrics(a, b)
    assert m.max_abs_diff == 255 and not vd.is_reencode_noise(m)


def test_thresholds_use_unrounded_values() -> None:
    a = Image.new("RGBA", (1024, 1024), "black")
    b = a.copy()
    b.paste((13, 0, 0, 255), (0, 0, 520, 1))
    m, _ = vd.compute_visual_diff_metrics(a, b, build_heatmap=False)
    assert m.changed_pixel_ratio == 520 / 1024**2 and vd.is_reencode_noise(m)
    assert not vd.is_reencode_noise(m, max_changed_ratio=m.changed_pixel_ratio)
    rows, tail = divmod(106476, 1024)
    b.paste((9, 0, 0, 255), (0, 0, 1024, rows))
    b.paste((9, 0, 0, 255), (0, rows, tail, rows + 1))
    m, _ = vd.compute_visual_diff_metrics(a, b, build_heatmap=False)
    assert 45 < m.psnr_db < 45.005 and vd.is_reencode_noise(m)
    assert not vd.is_reencode_noise(m, min_psnr_db=m.psnr_db)


@pytest.mark.parametrize("size,side,bg,fg", [
    (2048, 20, (0, 0, 0, 0), (0, 0, 0, 255)),
    (4096, 32, (220, 200, 190, 255), (10, 10, 10, 255)),
])
def test_dense_edit_survives_global_psnr(size, side, bg, fg) -> None:
    a = Image.new("RGBA", (size, size), bg)
    b = a.copy()
    b.paste(fg, (101, 101, 101 + side, 101 + side))
    m, _ = vd.compute_visual_diff_metrics(a, b, build_heatmap=False)
    assert m.psnr_db > 45 and m.changed_pixel_ratio < 0.0005
    assert not vd.is_reencode_noise(m)


def test_partial_tile_and_sparse_noise() -> None:
    a = Image.new("RGBA", (516, 516), "black")
    b = a.copy()
    b.paste((64, 0, 0, 255), (512, 512, 516, 516))
    m, _ = vd.compute_visual_diff_metrics(a, b)
    assert not vd.is_reencode_noise(m)
    b.putpixel((515, 515), (0, 0, 0, 255))
    m, _ = vd.compute_visual_diff_metrics(a, b)
    assert vd.is_reencode_noise(m)


def test_native_matches_pillow(monkeypatch: pytest.MonkeyPatch) -> None:
    if vd._native_stats is None:
        pytest.skip("requires the optional native pixel scanner")
    rng = random.Random(42)
    for size in [(1, 1), (7, 9), (16, 16), (97, 61), (256, 256)]:
        a, b = [Image.frombytes("RGBA", size, rng.randbytes(4 * size[0] * size[1])) for _ in range(2)]
        for threshold in (0, 8, 128, 255):
            native, _ = vd.compute_visual_diff_metrics(a, b, threshold, build_heatmap=False)
            with monkeypatch.context() as mp:
                mp.setattr(vd, "_native_stats", None)
                fallback, _ = vd.compute_visual_diff_metrics(a, b, threshold, build_heatmap=False)
            assert native == fallback
    with pytest.raises(ValueError):
        vd._native_stats(b"abc", b"abc", 1, 8, 12)
    with pytest.raises(ValueError):
        vd._native_stats(bytes(4), bytes(8), 1, 8, 12)
    with pytest.raises(ValueError):
        vd._native_stats(bytes(4), bytes(4), 0, 8, 12)
