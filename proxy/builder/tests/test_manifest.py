from __future__ import annotations

from stella_builder.manifest import parse_manifest, resolve_manifest_chain


def test_resolve_manifest_chain_layers_and_steps() -> None:
    base_raw = (
        "$RES_VER:2610161416\n"
        "$CLIENT_VER:2.0.0\n"
        "$GAME_VER:2.1.1\n"
        "$BIN_DIFF_PATCH_VER:2\n"
        "char_2d_10801.unity3d|aaaa0000aaaa0000aaaa0000aaaa0000|1000|111|\n"
        "icon-0.unity3d|bbbb0000bbbb0000bbbb0000bbbb0000|2000|222|\n"
    ).encode("utf-8")

    p1_raw = (
        "$RES_VER:2611010000\n"
        "$CLIENT_VER:2.0.0\n"
        "$GAME_VER:2.1.1\n"
        "$BIN_DIFF_PATCH_FILE:p_1_u.icon-0.unity3d|11110000111100001111000011110000|50|@cccc0000cccc0000cccc0000cccc0000|U\n"
        "$BIN_DIFF_PATCH_FILE:p_1_n.ui_gachacover_cover_20161.unity3d|22220000222200002222000022220000|3000|@dddd0000dddd0000dddd0000dddd0000|N\n"
        "char_2d_10801.unity3d|aaaa0000aaaa0000aaaa0000aaaa0000|1000|111|\n"
        "icon-0.unity3d|cccc0000cccc0000cccc0000cccc0000|2100|333|\n"
        "ui_gachacover_cover_20161.unity3d|dddd0000dddd0000dddd0000dddd0000|3000|444|\n"
    ).encode("utf-8")

    p2_raw = (
        "$RES_VER:2611262000\n"
        "$CLIENT_VER:2.0.0\n"
        "$GAME_VER:2.1.1\n"
        "$BIN_DIFF_PATCH_FILE:p_2_u.icon-0.unity3d|33330000333300003333000033330000|60|@eeee0000eeee0000eeee0000eeee0000|U\n"
        "char_2d_10801.unity3d|aaaa0000aaaa0000aaaa0000aaaa0000|1000|111|\n"
        "icon-0.unity3d|eeee0000eeee0000eeee0000eeee0000|2200|555|\n"
        "ui_gachacover_cover_20161.unity3d|dddd0000dddd0000dddd0000dddd0000|3000|444|\n"
    ).encode("utf-8")

    base = parse_manifest(base_raw)
    assert base.bin_diff_patch_ver == 2
    latest, assets = resolve_manifest_chain(base, [(1, parse_manifest(p1_raw)), (2, parse_manifest(p2_raw))])

    assert latest.res_ver == "2611262000"
    assert assets["char_2d_10801.unity3d"].layer == "IR"
    assert assets["char_2d_10801.unity3d"].patch_steps == []

    assert assets["icon-0.unity3d"].layer == "PS"
    assert [s.patch_filename for s in assets["icon-0.unity3d"].patch_steps] == [
        "p_1_u.icon-0.unity3d",
        "p_2_u.icon-0.unity3d",
    ]
    assert assets["icon-0.unity3d"].latest_entry.md5 == "eeee0000eeee0000eeee0000eeee0000"

    assert assets["ui_gachacover_cover_20161.unity3d"].layer == "PS"
    assert assets["ui_gachacover_cover_20161.unity3d"].base_entry is None
    assert [s.op for s in assets["ui_gachacover_cover_20161.unity3d"].patch_steps] == ["N"]
