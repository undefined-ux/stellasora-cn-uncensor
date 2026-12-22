from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import json

from PIL import Image, ImageDraw
from stella_builder.classifier import BuildPolicy, analyze_bundle_pair, classify_bundle_family
from stella_builder.unity_fs import BundlePPtrSummary, TextureInfo, canonical_texture_name
from stella_builder.verifier import VerificationError, verify_cross_bundle_references
from stella_builder.visual_diff import compute_visual_diff_metrics, is_reencode_noise
import pytest


def test_bundle_family_classification() -> None:
    assert classify_bundle_family("char_2d_10801.unity3d") == "char_2d"
    assert classify_bundle_family("char_avg_2d_avg3_173.unity3d") == "char_avg_2d"
    assert classify_bundle_family("char_l2d_10801.unity3d") == "char_l2d"
    assert classify_bundle_family("disc_4008.unity3d") == "disc"
    assert classify_bundle_family("disc_l2d_4008.unity3d") == "disc_l2d"
    assert classify_bundle_family("icon-0.unity3d") == "icon"
    assert classify_bundle_family("icon-f.unity3d") == "icon"
    assert classify_bundle_family("npc_2d_917302.unity3d") == "npc_2d"
    assert classify_bundle_family("npc_l2d_917302.unity3d") == "npc_l2d"
    assert classify_bundle_family("ui_gachacover_cover_20161.unity3d") == "ui_gachacover_cover"
    # Non-art bundles must be ignored
    assert classify_bundle_family("ui_characterlistex.unity3d") is None
    assert classify_bundle_family("audio.unity3d") is None
    assert classify_bundle_family("data.arcx") is None


def test_icon_whitelist_and_denylist() -> None:
    policy = BuildPolicy()
    assert policy.is_icon_texture_allowed("head_12602_XL")
    assert policy.is_icon_texture_allowed("outfit_3004")
    assert policy.is_icon_texture_allowed("ep_character_11801")
    assert policy.is_icon_texture_allowed("ep_event_10110_bg")
    assert policy.is_icon_texture_allowed("fatecard_001")

    assert not policy.is_icon_texture_allowed("ep_sidestory08_bg")
    assert not policy.is_icon_texture_allowed("zs_10113_title_logo_lang")
    assert not policy.is_icon_texture_allowed("head_dictionary_101")
    assert not policy.is_icon_texture_allowed("ep_event_tab_01")

    assert policy.is_texture_excluded("ui_gachacover_cover_20161.unity3d", "bg_gacha_20161")
    assert not policy.is_texture_excluded("ui_gachacover_cover_20161.unity3d", "bg_gacha_20161_4")


def test_canonical_sactx_name() -> None:
    assert (
        canonical_texture_name("sactx-0-1024x2048-BC7-avg3_173_a-88e5e3b3")
        == "sactx-0-1024x2048-BC7-avg3_173_a"
    )
    assert canonical_texture_name("outfit_3019_a") == "outfit_3019_a"


def test_dependent_on_foreign_bundle_promotes_to_reuse_foreign(monkeypatch: pytest.MonkeyPatch) -> None:
    cn_tex = TextureInfo(
        name="11801_CG",
        canonical_name="11801_CG",
        path_id=1,
        width=2400,
        height=1700,
        texture_format=49,
        mip_count=1,
        stream_node="CAB-1.resS",
        stream_offset=0,
        stream_size=16,
        raw_len=16,
        raw_sha256="a" * 64,
        is_stream=True,
    )
    cn_extra = TextureInfo(
        name="texture_00",
        canonical_name="texture_00",
        path_id=2,
        width=2048,
        height=2048,
        texture_format=49,
        mip_count=1,
        stream_node="CAB-1.resS",
        stream_offset=16,
        stream_size=16,
        raw_len=16,
        raw_sha256="b" * 64,
        is_stream=True,
    )
    f_tex = TextureInfo(
        name="11801_CG",
        canonical_name="11801_CG",
        path_id=10,
        width=2400,
        height=1700,
        texture_format=49,
        mip_count=1,
        stream_node="CAB-2.resS",
        stream_offset=0,
        stream_size=16,
        raw_len=16,
        raw_sha256="a" * 64,  # Same texture as CN -> would have been skipped as official_covered_no_write!
        is_stream=True,
    )

    def fake_inspect_textures(data: bytes):
        if data == b"CN":
            return [cn_tex, cn_extra], {1: b"0" * 16, 2: b"1" * 16}
        return [f_tex], {10: b"0" * 16}

    monkeypatch.setattr("stella_builder.classifier.inspect_textures", fake_inspect_textures)
    monkeypatch.setattr(
        "stella_builder.classifier.inspect_container_paths",
        lambda _: ["assets/assetbundles/actor2d/character/11801/11801_l.prefab"],
    )

    # Without foreign_base_dependencies, it is skipped as official_covered_no_write
    skip_plan, _ = analyze_bundle_pair("char_2d_11101.unity3d", "char_2d", "PS", b"CN", b"INTL", BuildPolicy())
    assert skip_plan.strategy == "skip"
    assert skip_plan.reason == "official_covered_no_write"

    # With foreign_base_dependencies, it MUST be promoted to reuse_foreign to preserve cross-bundle PPtrs
    promoted_plan, _ = analyze_bundle_pair(
        "char_2d_11101.unity3d",
        "char_2d",
        "PS",
        b"CN",
        b"INTL",
        BuildPolicy(),
        foreign_base_dependencies=["char_l2d_11101.unity3d"],
    )
    assert promoted_plan.strategy == "reuse_foreign"
    assert promoted_plan.reason == "dependent_on_foreign_bundle:char_l2d_11101.unity3d"


def test_verify_cross_bundle_references_detects_dangling_pptrs() -> None:
    l2d_intl = BundlePPtrSummary(
        bundle_name="char_l2d_11801.unity3d",
        cab_name="CAB-0eff",
        own_path_ids=frozenset({100, 200, 300}),
        external_refs={},
    )
    c2d_intl = BundlePPtrSummary(
        bundle_name="char_2d_11801.unity3d",
        cab_name="CAB-bdb1",
        own_path_ids=frozenset({1, 2}),
        external_refs={"CAB-0eff": frozenset({100, 200})},
    )
    edges, pptrs = verify_cross_bundle_references(
        {"char_l2d_11801.unity3d": l2d_intl, "char_2d_11801.unity3d": c2d_intl}
    )
    assert edges == 1
    assert pptrs == 2

    # CN-based char_2d referencing CN path_ids (999, 888) missing in INTL L2D MUST fail!
    c2d_cn_broken = BundlePPtrSummary(
        bundle_name="char_2d_11801.unity3d",
        cab_name="CAB-bdb1",
        own_path_ids=frozenset({1, 2}),
        external_refs={"CAB-0eff": frozenset({999, 888})},
    )
    with pytest.raises(VerificationError, match="Cross-bundle PPtr integrity check FAILED"):
        verify_cross_bundle_references(
            {"char_l2d_11801.unity3d": l2d_intl},
            extra_dependent_summaries={"char_2d_11801.unity3d": c2d_cn_broken},
        )


def _mk_tex(name: str, pid: int, sha: str, w: int = 256, h: int = 256, off: int = 0) -> TextureInfo:
    return TextureInfo(
        name=name,
        canonical_name=canonical_texture_name(name),
        path_id=pid,
        width=w,
        height=h,
        texture_format=25,
        mip_count=1,
        stream_node="CAB-1.resS",
        stream_offset=off,
        stream_size=16,
        raw_len=16,
        raw_sha256=sha,
        is_stream=True,
    )


def test_is_reencode_noise_distinguishes_codec_jitter_from_small_localized_edit() -> None:
    base = Image.new("RGBA", (512, 512), (100, 120, 140, 255))

    # 1. Pure ±1 BC7 rounding noise across image -> filtered
    jitter = Image.new("RGBA", (512, 512), (101, 120, 139, 255))
    m_jitter, _ = compute_visual_diff_metrics(base, jitter, build_heatmap=False)
    assert is_reencode_noise(m_jitter)

    # 2. Sparse 4px alpha-edge artifact on 512x512 -> high PSNR + tiny ratio -> filtered
    speckle = base.copy()
    for x in range(4):
        speckle.putpixel((x, 0), (255, 0, 0, 255))
    m_speckle, _ = compute_visual_diff_metrics(base, speckle, build_heatmap=False)
    assert is_reencode_noise(m_speckle)

    # 3. Transparent-only hidden RGB garbage (alpha=0) -> zero visible diff -> filtered
    t_cn = Image.new("RGBA", (256, 256), (10, 20, 30, 0))
    t_fn = Image.new("RGBA", (256, 256), (250, 180, 90, 0))
    m_trans, _ = compute_visual_diff_metrics(t_cn, t_fn, build_heatmap=False)
    assert m_trans.changed_pixel_ratio == 0.0
    assert is_reencode_noise(m_trans)

    # 4. Small localized high-contrast censorship edit (32x32 on 2048x2048 -> 0.024% area, low PSNR) -> MUST keep!
    big_cn = Image.new("RGBA", (2048, 2048), (220, 200, 190, 255))
    big_fn = big_cn.copy()
    ImageDraw.Draw(big_fn).rectangle((100, 100, 131, 131), fill=(10, 10, 10, 255))
    m_local, _ = compute_visual_diff_metrics(big_cn, big_fn, build_heatmap=False)
    assert m_local.changed_pixel_ratio < 0.0005
    assert m_local.psnr_db < 45.0
    assert not is_reencode_noise(m_local)

    # 5. Dimension mismatch -> never discarded as re-encode noise
    resized = Image.new("RGBA", (256, 256), (100, 120, 140, 255))
    m_resized, _ = compute_visual_diff_metrics(base, resized, build_heatmap=False)
    assert m_resized.resized_for_compare
    assert not is_reencode_noise(m_resized)


def _mock_images(monkeypatch: pytest.MonkeyPatch, images: dict[int, Image.Image]) -> None:
    def index(_data):
        return {
            pid: SimpleNamespace(read=lambda img=img: SimpleNamespace(image=img.copy()))
            for pid, img in images.items()
        }

    monkeypatch.setattr("stella_builder.unity_fs.TexturePairDecoder._index", staticmethod(index))


def test_classifier_skips_reencode_noise_only_and_patches_only_real_diffs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    noise_cn_img = Image.new("RGBA", (256, 256), (80, 90, 100, 255))
    noise_fn_img = Image.new("RGBA", (256, 256), (81, 90, 100, 255))
    real_cn_img = Image.new("RGBA", (256, 256), (80, 90, 100, 255))
    real_fn_img = Image.new("RGBA", (256, 256), (240, 40, 60, 255))

    t_noise_cn = _mk_tex("4035_sky", 1, "a" * 64, off=0)
    t_noise_fn = _mk_tex("4035_sky", 11, "b" * 64, off=0)
    t_real_cn = _mk_tex("4035_B", 2, "c" * 64, off=16)
    t_real_fn = _mk_tex("4035_B", 12, "d" * 64, off=16)

    _mock_images(monkeypatch, {
        1: noise_cn_img, 11: noise_fn_img, 2: real_cn_img, 12: real_fn_img, 3: noise_cn_img, 13: noise_fn_img,
    })

    # Case 1: Noise-only disc -> skipped as reencode_noise_only
    monkeypatch.setattr(
        "stella_builder.classifier.inspect_textures",
        lambda data: ([t_noise_cn], {1: b"0" * 16}) if data == b"CN" else ([t_noise_fn], {11: b"1" * 16}),
    )
    skip_plan, _ = analyze_bundle_pair("disc_4025.unity3d", "disc", "PS", b"CN", b"INTL", BuildPolicy())
    assert skip_plan.strategy == "skip"
    assert skip_plan.reason == "reencode_noise_only"
    assert skip_plan.stats["filtered_noise_textures"] == 1
    assert any(e.kind == "reencode_noise" and e.subject == "4035_sky" for e in skip_plan.exceptions)

    # Case 1b: Same noise-only cover -> skipped as cover_reencode_noise_only
    cover_plan, _ = analyze_bundle_pair(
        "ui_gachacover_cover_20166.unity3d", "ui_gachacover_cover", "PS", b"CN", b"INTL", BuildPolicy()
    )
    assert cover_plan.strategy == "skip"
    assert cover_plan.reason == "cover_reencode_noise_only"
    assert cover_plan.stats["filtered_noise_textures"] == 1

    # Case 1c: Opt-out via BuildPolicy.from_json(filter_reencode_noise=false) restores legacy raw-hash behavior
    pol_path = tmp_path / "policy.json"
    pol_path.write_text(json.dumps({"filter_reencode_noise": False}), encoding="utf-8")
    no_filter = BuildPolicy.from_json(pol_path)
    assert no_filter.filter_reencode_noise is False
    legacy_plan, _ = analyze_bundle_pair("disc_4025.unity3d", "disc", "PS", b"CN", b"INTL", no_filter)
    assert legacy_plan.strategy == "patch_textures"
    assert len(legacy_plan.authorized_slices) == 1

    # Case 2: Mixed disc (1 noise + 1 real diff) -> only real diff texture is authorized
    monkeypatch.setattr(
        "stella_builder.classifier.inspect_textures",
        lambda data: (
            ([t_noise_cn, t_real_cn], {1: b"0" * 16, 2: b"2" * 16})
            if data == b"CN"
            else ([t_noise_fn, t_real_fn], {11: b"1" * 16, 12: b"3" * 16})
        ),
    )
    mixed_plan, _ = analyze_bundle_pair("disc_4035.unity3d", "disc", "PS", b"CN", b"INTL", BuildPolicy())
    assert mixed_plan.strategy == "patch_textures"
    assert mixed_plan.reason == "cn_base_patch_1_textures"
    assert [s.texture_name for s in mixed_plan.authorized_slices] == ["4035_B"]
    assert mixed_plan.stats["filtered_noise_textures"] == 1

    # Case 3: Non-cen L2D with noise-only texture diff -> skipped
    monkeypatch.setattr("stella_builder.classifier.inspect_container_paths", lambda _: ["assets/char/l2d/normal.prefab"])
    monkeypatch.setattr(
        "stella_builder.classifier.inspect_textures",
        lambda data: ([t_noise_cn], {1: b"0" * 16}) if data == b"CN" else ([t_noise_fn], {11: b"1" * 16}),
    )
    l2d_plan, _ = analyze_bundle_pair("char_l2d_16602.unity3d", "char_l2d", "PS", b"CN", b"INTL", BuildPolicy())
    assert l2d_plan.strategy == "skip"
    assert l2d_plan.reason == "noncen_l2d_reencode_noise_only"

    # Case 4: Icon pack with allowed noise-only texture -> skipped as icon_reencode_noise_only
    t_icon_cn = _mk_tex("head_16601_XL", 3, "e" * 64)
    t_icon_fn = _mk_tex("head_16601_XL", 13, "f" * 64)
    monkeypatch.setattr(
        "stella_builder.classifier.inspect_textures",
        lambda data: ([t_icon_cn], {3: b"0" * 16}) if data == b"CN" else ([t_icon_fn], {13: b"1" * 16}),
    )
    icon_plan, _ = analyze_bundle_pair("icon-2.unity3d", "icon", "PS", b"CN", b"INTL", BuildPolicy())
    assert icon_plan.strategy == "skip"
    assert icon_plan.reason == "icon_reencode_noise_only"
    assert icon_plan.stats["filtered_noise_textures"] == 1


@pytest.mark.parametrize("bad", ["false", "true", 0, 1, None])
def test_filter_setting_requires_json_boolean(tmp_path: Path, bad) -> None:
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({"filter_reencode_noise": bad}), encoding="utf-8")
    with pytest.raises(ValueError, match="filter_reencode_noise"):
        BuildPolicy.from_json(path)


@pytest.mark.parametrize("change", [
    {"mip_count": 2}, {"texture_format": 4}, {"is_stream": False}, {"stream_size": 32}, {"width": 128},
])
def test_mixed_spec_mismatch_cannot_be_filtered(monkeypatch: pytest.MonkeyPatch, change) -> None:
    cn = [_mk_tex("head_a", 1, "a"), _mk_tex("head_b", 2, "b")]
    other = [replace(_mk_tex("head_a", 11, "c"), **change), _mk_tex("head_b", 12, "d")]
    monkeypatch.setattr("stella_builder.classifier.inspect_textures", lambda data: (cn if data == b"cn" else other, {}))
    monkeypatch.setattr("stella_builder.classifier.inspect_container_paths", lambda data: [])
    black = Image.new("RGBA", (256, 256), "black")
    _mock_images(monkeypatch, {1: black, 11: black, 2: black, 12: Image.new("RGBA", black.size, "white")})

    def analyze(family):
        return analyze_bundle_pair("n", family, "PS", b"cn", b"intl", BuildPolicy())[0]

    cover = analyze("ui_gachacover_cover")
    assert cover.reason == "cover_deferred_spec_mismatch" and not cover.authorized_slices
    assert [e.kind for e in cover.exceptions] == ["deferred_cover"]
    icon = analyze("icon")
    assert [e.kind for e in icon.exceptions] == ["spec_mismatch"]
    assert [sl.texture_name for sl in icon.authorized_slices] == ["head_b"]
    assert analyze("disc").strategy == "reuse_foreign"
    assert analyze("char_l2d").stats["diff_textures"] == 2


def test_noise_with_cn_extra_and_missing_decode(monkeypatch: pytest.MonkeyPatch) -> None:
    cn = [_mk_tex("sky", 1, "a"), _mk_tex("extra", 2, "b")]
    other = [_mk_tex("sky", 11, "c")]
    monkeypatch.setattr("stella_builder.classifier.inspect_textures", lambda data: (cn if data == b"cn" else other, {}))
    black = Image.new("RGBA", (256, 256), "black")
    _mock_images(monkeypatch, {1: black})
    plan, _ = analyze_bundle_pair("n", "disc", "PS", b"cn", b"intl", BuildPolicy())
    assert plan.strategy == "patch_textures"
    _mock_images(monkeypatch, {1: black, 11: black})
    plan, _ = analyze_bundle_pair("n", "disc", "PS", b"cn", b"intl", BuildPolicy())
    assert plan.reason == "official_covered_no_write"
    assert "All 1 common textures" in plan.exceptions[-1].detail
    assert "0 identical, 1 re-encode noise" in plan.exceptions[-1].detail
