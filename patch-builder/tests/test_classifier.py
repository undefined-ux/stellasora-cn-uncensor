from __future__ import annotations

from stella_builder.classifier import BuildPolicy, analyze_bundle_pair, classify_bundle_family
from stella_builder.unity_fs import BundlePPtrSummary, TextureInfo, canonical_texture_name
from stella_builder.verifier import VerificationError, verify_cross_bundle_references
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
