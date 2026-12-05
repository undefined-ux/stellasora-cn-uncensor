from __future__ import annotations

import hashlib
import json
from pathlib import Path

from stella_builder.cdn import REGIONS, IndexedFile, RegionSnapshot, decode_cdn_index, encode_cdn_index
from stella_builder.manifest import ManifestEntry, ParsedManifest, ResolvedAssetState, parse_manifest
from stella_builder.worker_bundle import (
    FOLDER_INDEX_SHARDS,
    WORKER_MANIFEST_FILENAME,
    WORKER_MANIFEST_SCHEMA,
    export_worker_bundle,
    extract_worker_manifest_assets,
    folder_index_shard,
    is_worker_manifest_current,
)


def test_encode_decode_cdn_index_roundtrip() -> None:
    folder_hash = "73787d6612412a5fcc174839413f276d"
    entries = {
        "ss_and.mani": IndexedFile("ss_and.mani", f"140/{folder_hash}", "1" * 32),
        "icon-0.unity3d": IndexedFile("icon-0.unity3d", f"141/{folder_hash}", "2" * 32),
    }
    blob = encode_cdn_index(entries, REGIONS["cn"].index_key)
    decoded = decode_cdn_index(blob, REGIONS["cn"].index_key)
    assert decoded == entries


def test_export_worker_bundle_prerenders_meta_manifests_and_full_assets(tmp_path: Path) -> None:
    full_dir = tmp_path / "full"
    out_dir = tmp_path / "r2-site"
    (full_dir / "data" / "full").mkdir(parents=True)

    folder_hash = "73787d6612412a5fcc174839413f276d"
    off_icon_md5 = "a" * 32
    off_other_md5 = "b" * 32
    new_icon_payload = b"FULL_UNCENSORED_ICON_BUNDLE_DATA"
    new_icon_md5 = hashlib.md5(new_icon_payload).hexdigest()
    (full_dir / "data" / "full" / "icon-0.unity3d").write_bytes(new_icon_payload)

    main_text = "\n".join(
        [
            "$RES_VER:2611261959",
            "$GAME_VER:2.1.1",
            "$BIN_DIFF_PATCH_VER:1",
            "$BIN_DIFF_PATCH_INFO:1|2611261959|2|300|0",
            f"icon-0.unity3d|{off_icon_md5}|100|1111|0",
            f"other.unity3d|{off_other_md5}|50|2222|0",
        ]
    )
    patch_text = "\n".join(
        [
            "$RES_VER:2611261959",
            "$BIN_DIFF_PATCH_FILE:p_1_u.icon-0.unity3d|" + ("c" * 32) + "|120|0",
            "$BIN_DIFF_PATCH_FILE:p_1_n.other.unity3d|" + off_other_md5 + "|180|0",
            f"icon-0.unity3d|{off_icon_md5}|100|1111|0",
            f"other.unity3d|{off_other_md5}|50|2222|0",
        ]
    )
    main_raw = main_text.encode("utf-8")
    patch_raw = patch_text.encode("utf-8")

    cn_index = {
        "ss_and.mani": IndexedFile("ss_and.mani", f"140/{folder_hash}", hashlib.md5(main_raw).hexdigest()),
        "p_1_m.ss_and.mani": IndexedFile("p_1_m.ss_and.mani", f"140/{folder_hash}", hashlib.md5(patch_raw).hexdigest()),
        "icon-0.unity3d": IndexedFile("icon-0.unity3d", f"140/{folder_hash}", off_icon_md5),
        "other.unity3d": IndexedFile("other.unity3d", f"140/{folder_hash}", off_other_md5),
    }
    parsed_main = parse_manifest(main_raw)
    cn_snap = RegionSnapshot(
        region="cn",
        platform="and",
        index=cn_index,
        base_manifest=parsed_main,
        latest_manifest=parsed_main,
        assets={
            "icon-0.unity3d": ResolvedAssetState(
                name="icon-0.unity3d",
                layer="PS",
                base_entry=ManifestEntry("icon-0.unity3d", off_icon_md5, 100, "1111"),
                latest_entry=ManifestEntry("icon-0.unity3d", off_icon_md5, 100, "1111"),
                patch_steps=[],
            )
        },
        raw_manifests={
            "ss_and.mani": main_raw,
            "p_1_m.ss_and.mani": patch_raw,
        },
    )

    (full_dir / "proxy-routes.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "mode": "full-pack",
                "platform": "and",
                "routes": {
                    "icon-0.unity3d": {
                        "action": "local",
                        "proxyTarget": "data/full/icon-0.unity3d",
                        "official": {"md5": off_icon_md5, "size": 100, "crc": "1111"},
                        "target": {
                            "localPath": "data/full/icon-0.unity3d",
                            "md5": new_icon_md5,
                            "size": len(new_icon_payload),
                            "crc": "9999",
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (full_dir / "build-report.json").write_text(
        json.dumps(
            {
                "mode": "full-pack",
                "platform": "and",
                "cn": {
                    "gameVersion": "2.1.1",
                    "baseResVer": "2610161355",
                    "latestResVer": "2611261959",
                    "patchCount": 1,
                    "totalManifestAssets": 2,
                },
                "foreign": {
                    "region": "intl",
                    "gameVersion": "2.1.1",
                    "baseResVer": "2610161408",
                    "latestResVer": "2611251726",
                    "patchCount": 1,
                    "totalManifestAssets": 2,
                },
            }
        ),
        encoding="utf-8",
    )

    res = export_worker_bundle(full_dir=full_dir, out_dir=out_dir, cn_snapshot=cn_snap)
    assert res["total_full_assets"] == 1
    assert res["prerendered_manifests"] == 2

    plat_dir = out_dir / "and"
    wm = json.loads((plat_dir / WORKER_MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert not (plat_dir / "worker-manifest.json").exists()
    assert wm["schema"] == WORKER_MANIFEST_SCHEMA
    assert wm["mode"] == "prerendered-full"
    assert is_worker_manifest_current(wm) is True

    meta_ref = wm["metaFile"]
    main_ref = wm["manifestFiles"]["ss_and.mani"]
    patch_ref = wm["manifestFiles"]["p_1_m.ss_and.mani"]
    icon_ref = wm["routes"]["icon-0.unity3d"]

    rewritten_main = (plat_dir / main_ref["r2Key"]).read_text(encoding="utf-8")
    assert f"$BIN_DIFF_PATCH_INFO:1|2611261959|2|{180 + len(new_icon_payload)}|0" in rewritten_main
    assert f"icon-0.unity3d|{new_icon_md5}|{len(new_icon_payload)}|9999|0" in rewritten_main

    rewritten_patch = (plat_dir / patch_ref["r2Key"]).read_text(encoding="utf-8")
    assert "p_1_u.icon-0.unity3d" not in rewritten_patch
    assert f"$BIN_DIFF_PATCH_FILE:p_1_n.icon-0.unity3d|{new_icon_md5}|{len(new_icon_payload)}|0|N" in rewritten_patch
    assert "p_1_n.other.unity3d" in rewritten_patch

    meta_bytes = (plat_dir / meta_ref["r2Key"]).read_bytes()
    decoded_meta = decode_cdn_index(meta_bytes, REGIONS["cn"].index_key)
    assert decoded_meta["ss_and.mani"].checksum == hashlib.md5(rewritten_main.encode("utf-8")).hexdigest()
    assert decoded_meta["p_1_m.ss_and.mani"].checksum == hashlib.md5(rewritten_patch.encode("utf-8")).hexdigest()
    assert decoded_meta["icon-0.unity3d"].checksum == new_icon_md5
    assert decoded_meta["p_1_n.icon-0.unity3d"].checksum == new_icon_md5
    assert decoded_meta["other.unity3d"].checksum == off_other_md5

    assert wm["metaMd5"] == hashlib.md5(meta_bytes).hexdigest()
    assert wm["manifestHashes"]["ss_and.mani"] == hashlib.md5(rewritten_main.encode("utf-8")).hexdigest()
    assert wm["folderIndex"]["shards"] == FOLDER_INDEX_SHARDS
    assert wm["folderIndex"]["hash"] == "fnv1a32"
    assert wm["folderIndex"]["rev"] == res["folder_index_rev"]
    assert wm["folderIndex"]["totalEntries"] == len(cn_index) + 1
    assert icon_ref["r2Key"] == f"data/full/{new_icon_md5[:12]}--icon-0.unity3d"
    assert icon_ref["flatName"] == f"asset--{new_icon_md5[:12]}--icon-0.unity3d"
    assert (plat_dir / icon_ref["r2Key"]).read_bytes() == new_icon_payload

    flat_dir = out_dir / "and-flat"
    assert (flat_dir / WORKER_MANIFEST_FILENAME).is_file()
    assert not (flat_dir / "worker-manifest.json").exists()
    assert (flat_dir / meta_ref["flatName"]).read_bytes() == meta_bytes
    assert (flat_dir / main_ref["flatName"]).read_text(encoding="utf-8") == rewritten_main
    assert (flat_dir / icon_ref["flatName"]).read_bytes() == new_icon_payload

    # Verify sharded CN folder index lookup matches every entry in both R2 and flat layouts
    flat_prefix = wm["folderIndex"]["flatPrefix"]
    r2_prefix = wm["folderIndex"]["r2Prefix"]
    for fname, idx_entry in cn_index.items():
        shard_id = folder_index_shard(fname, FOLDER_INDEX_SHARDS)
        shard_name = f"{flat_prefix}{shard_id:02x}.json"
        r2_shard = json.loads((plat_dir / r2_prefix / shard_name).read_text(encoding="utf-8"))
        flat_shard = json.loads((flat_dir / shard_name).read_text(encoding="utf-8"))
        assert r2_shard == flat_shard
        folder_idx = r2_shard["files"][fname]
        assert r2_shard["folders"][folder_idx] == idx_entry.folder

    # Verify N-1 retention helper captures every emitted immutable file in both layouts
    keep_flat, keep_r2 = extract_worker_manifest_assets(wm)
    assert meta_ref["flatName"] in keep_flat
    assert main_ref["flatName"] in keep_flat
    assert icon_ref["flatName"] in keep_flat
    assert f"{flat_prefix}00.json" in keep_flat
    assert meta_ref["r2Key"] in keep_r2
    assert main_ref["r2Key"] in keep_r2
    assert icon_ref["r2Key"] in keep_r2
    assert f"{r2_prefix}/{flat_prefix}00.json" in keep_r2

    # Legacy schema v1 manifest without folderIndex/metaFile must fail current-schema check
    legacy_v1 = {"schema": 1, "platform": "and", "manifests": ["ss_and.mani"], "routes": {"icon-0.unity3d": {"r2Key": "data/full/icon-0.unity3d"}}}
    assert is_worker_manifest_current(legacy_v1) is False
    legacy_flat, legacy_r2 = extract_worker_manifest_assets(legacy_v1)
    assert "meta--and.html" in legacy_flat
    assert "manifest--ss_and.mani" in legacy_flat
    assert "icon-0.unity3d" in legacy_flat
    assert "data/full/icon-0.unity3d" in legacy_r2


def test_export_worker_bundle_injects_latest_patch_n_for_all_routes_across_multi_patch(tmp_path: Path) -> None:
    full_dir = tmp_path / "full"
    out_dir = tmp_path / "r2-site"
    (full_dir / "data" / "full").mkdir(parents=True)

    folder_hash = "73787d6612412a5fcc174839413f276d"
    icon_payload = b"NEW_ICON_BYTES_FOR_OTA"
    npc_payload = b"INTL_ONLY_UPDATED_NPC_BYTES"
    icon_md5 = hashlib.md5(icon_payload).hexdigest()
    npc_md5 = hashlib.md5(npc_payload).hexdigest()
    (full_dir / "data" / "full" / "icon-0.unity3d").write_bytes(icon_payload)
    (full_dir / "data" / "full" / "npc_2d_917402.unity3d").write_bytes(npc_payload)

    off_icon = "1" * 32
    off_npc = "2" * 32
    off_other = "3" * 32

    main_raw = "\n".join(
        [
            "$RES_VER:2610161355",
            "$GAME_VER:2.2.0",
            "$BIN_DIFF_PATCH_VER:2",
            "$BIN_DIFF_PATCH_INFO:1|2612031652|2|500",
            "$BIN_DIFF_PATCH_INFO:2|2612041346|1|200",
            f"icon-0.unity3d|{off_icon}|100|111|",
            f"npc_2d_917402.unity3d|{off_npc}|200|222|",
            f"other.unity3d|{off_other}|300|333|",
        ]
    ).encode("utf-8")
    p1_raw = "\n".join(
        [
            "$RES_VER:2612031652",
            f"$BIN_DIFF_PATCH_FILE:p_1_u.icon-0.unity3d|{'a'*32}|300|@{off_icon}|U",
            f"$BIN_DIFF_PATCH_FILE:p_1_u.other.unity3d|{'b'*32}|200|@{off_other}|U",
            f"icon-0.unity3d|{off_icon}|100|111|",
            f"npc_2d_917402.unity3d|{off_npc}|200|222|",
            f"other.unity3d|{off_other}|300|333|",
        ]
    ).encode("utf-8")
    p2_raw = "\n".join(
        [
            "$RES_VER:2612041346",
            f"$BIN_DIFF_PATCH_FILE:p_2_u.other.unity3d|{'c'*32}|200|@{off_other}|U",
            f"icon-0.unity3d|{off_icon}|100|111|",
            f"npc_2d_917402.unity3d|{off_npc}|200|222|",
            f"other.unity3d|{off_other}|300|333|",
        ]
    ).encode("utf-8")

    cn_index = {
        "ss_and.mani": IndexedFile("ss_and.mani", f"140/{folder_hash}", hashlib.md5(main_raw).hexdigest()),
        "p_1_m.ss_and.mani": IndexedFile("p_1_m.ss_and.mani", f"152/{folder_hash}", hashlib.md5(p1_raw).hexdigest()),
        "p_2_m.ss_and.mani": IndexedFile("p_2_m.ss_and.mani", f"154/{folder_hash}", hashlib.md5(p2_raw).hexdigest()),
        "icon-0.unity3d": IndexedFile("icon-0.unity3d", f"140/{folder_hash}", off_icon),
        "npc_2d_917402.unity3d": IndexedFile("npc_2d_917402.unity3d", f"140/{folder_hash}", off_npc),
        "other.unity3d": IndexedFile("other.unity3d", f"140/{folder_hash}", off_other),
    }
    parsed_main = parse_manifest(main_raw)
    cn_snap = RegionSnapshot(
        region="cn",
        platform="and",
        index=cn_index,
        base_manifest=parsed_main,
        latest_manifest=parse_manifest(p2_raw),
        assets={},
        raw_manifests={
            "ss_and.mani": main_raw,
            "p_1_m.ss_and.mani": p1_raw,
            "p_2_m.ss_and.mani": p2_raw,
        },
    )
    (full_dir / "proxy-routes.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "mode": "full-pack",
                "platform": "and",
                "routes": {
                    "icon-0.unity3d": {
                        "action": "local",
                        "proxyTarget": "data/full/icon-0.unity3d",
                        "official": {"md5": off_icon, "size": 100, "crc": "111"},
                        "target": {"localPath": "data/full/icon-0.unity3d", "md5": icon_md5, "size": len(icon_payload), "crc": "901"},
                    },
                    "npc_2d_917402.unity3d": {
                        "action": "local",
                        "proxyTarget": "data/full/npc_2d_917402.unity3d",
                        "official": {"md5": off_npc, "size": 200, "crc": "222"},
                        "target": {"localPath": "data/full/npc_2d_917402.unity3d", "md5": npc_md5, "size": len(npc_payload), "crc": "902"},
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    (full_dir / "build-report.json").write_text(
        json.dumps(
            {
                "mode": "full-pack",
                "platform": "and",
                "cn": {"gameVersion": "2.2.0", "baseResVer": "2610161355", "latestResVer": "2612041346", "patchCount": 2, "totalManifestAssets": 3},
                "foreign": {"region": "intl", "gameVersion": "2.2.0", "baseResVer": "2610161408", "latestResVer": "2612041333", "patchCount": 2, "totalManifestAssets": 3},
            }
        ),
        encoding="utf-8",
    )

    export_worker_bundle(full_dir=full_dir, out_dir=out_dir, cn_snapshot=cn_snap)
    plat_dir = out_dir / "and"
    wm = json.loads((plat_dir / WORKER_MANIFEST_FILENAME).read_text(encoding="utf-8"))

    rewritten_main = (plat_dir / wm["manifestFiles"]["ss_and.mani"]["r2Key"]).read_text(encoding="utf-8")
    rewritten_p1 = (plat_dir / wm["manifestFiles"]["p_1_m.ss_and.mani"]["r2Key"]).read_text(encoding="utf-8")
    rewritten_p2 = (plat_dir / wm["manifestFiles"]["p_2_m.ss_and.mani"]["r2Key"]).read_text(encoding="utf-8")

    # Intermediate p_1_m strips p_1_u.icon-0 (avoiding duplicate intermediate downloads)
    assert "p_1_u.icon-0.unity3d" not in rewritten_p1
    assert "p_1_n.icon-0.unity3d" not in rewritten_p1
    assert "$BIN_DIFF_PATCH_INFO:1|2612031652|1|200" in rewritten_main

    # Latest p_2_m emits p_2_n for BOTH icon-0 (CN-updated in p1) AND npc_2d_917402 (never updated by CN)
    assert f"$BIN_DIFF_PATCH_FILE:p_2_n.icon-0.unity3d|{icon_md5}|{len(icon_payload)}|0|N" in rewritten_p2
    assert f"$BIN_DIFF_PATCH_FILE:p_2_n.npc_2d_917402.unity3d|{npc_md5}|{len(npc_payload)}|0|N" in rewritten_p2
    expected_p2_bytes = 200 + len(icon_payload) + len(npc_payload)
    assert f"$BIN_DIFF_PATCH_INFO:2|2612041346|3|{expected_p2_bytes}" in rewritten_main

    decoded_meta = decode_cdn_index((plat_dir / wm["metaFile"]["r2Key"]).read_bytes(), REGIONS["cn"].index_key)
    assert decoded_meta["p_2_n.icon-0.unity3d"].checksum == icon_md5
    assert decoded_meta["p_2_n.npc_2d_917402.unity3d"].checksum == npc_md5
