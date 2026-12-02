from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw

from stella_builder.discover import (
    compute_visual_diff_metrics,
    is_excluded_non_art_file,
    is_ui_localization_noise,
    pair_textures_accurate,
    render_triage_previews,
)
from stella_builder.unity_fs import TextureInfo


def _tex(name: str, pid: int, sha: str, canon: str | None = None) -> TextureInfo:
    return TextureInfo(
        name=name,
        canonical_name=canon or name,
        path_id=pid,
        width=256,
        height=256,
        texture_format=25,
        mip_count=1,
        stream_node="CAB-x.resS",
        stream_offset=0,
        stream_size=65536,
        raw_len=65536,
        raw_sha256=sha,
        is_stream=True,
    )


def test_excluded_and_ui_noise_filters() -> None:
    assert is_excluded_non_art_file("data.arcx")
    assert is_excluded_non_art_file("and.unity3d")
    assert is_excluded_non_art_file("font.unity3d")
    assert not is_excluded_non_art_file("ui_big_sprites.unity3d")

    assert is_ui_localization_noise("sactx-0-2048x2048-ASTC 4x4-SpriteAtlas_Language-cafcd08d")
    assert is_ui_localization_noise("sactx-0-1024x1024-ASTC 5x5-SpriteAtlas_Tab-5ca453d5")
    assert is_ui_localization_noise("LiberationSans SDF Atlas")
    assert not is_ui_localization_noise("zs_startowerhandbook_entrance03")


def test_pair_textures_accurate_cancels_identical_duplicates() -> None:
    # Two identical copies of 'fx_star' on both sides must cancel out instead of leaking to cn_only/f_only
    cn = [_tex("fx_star", 1, "aaa"), _tex("fx_star", 2, "aaa"), _tex("real_art", 3, "bbb")]
    fn = [_tex("fx_star", 10, "aaa"), _tex("fx_star", 11, "aaa"), _tex("real_art", 12, "ccc")]
    pairs, cn_only, f_only = pair_textures_accurate(cn, fn, {}, {})
    assert len(pairs) == 3
    assert cn_only == []
    assert f_only == []
    diffs = [(c.name, f.name) for c, f in pairs if c.raw_sha256 != f.raw_sha256]
    assert diffs == [("real_art", "real_art")]


def test_visual_diff_metrics_and_triage_preview(tmp_path: Path) -> None:
    cn_img = Image.new("RGBA", (200, 200), (100, 120, 140, 255))
    # Identical copy -> zero diff
    m_same, _ = compute_visual_diff_metrics(cn_img, cn_img.copy())
    assert m_same.changed_pixel_ratio == 0.0
    assert m_same.psnr_db == 99.0
    assert m_same.changed_bbox is None

    # Localized patch (40x40 box -> 4% of area) -> detected with bbox and zoomed crop
    intl_img = cn_img.copy()
    ImageDraw.Draw(intl_img).rectangle((20, 30, 59, 69), fill=(240, 20, 20, 255))
    m_diff, heatmap = compute_visual_diff_metrics(cn_img, intl_img)
    assert abs(m_diff.changed_pixel_ratio - 0.04) < 0.001
    assert m_diff.changed_bbox == (20, 30, 60, 70)
    assert m_diff.psnr_db < 30.0

    triptych = tmp_path / "out.diff.png"
    crop = tmp_path / "out.crop.png"
    ok, wrote_crop = render_triage_previews(cn_img, intl_img, heatmap, m_diff, triptych, crop)
    assert ok and triptych.is_file()
    assert wrote_crop and crop.is_file()
