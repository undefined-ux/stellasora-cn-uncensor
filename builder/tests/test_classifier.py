from __future__ import annotations

from stella_builder.classifier import BuildPolicy, classify_bundle_family
from stella_builder.unity_fs import canonical_texture_name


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
