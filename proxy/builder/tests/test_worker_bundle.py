from __future__ import annotations

import hashlib
import json
from pathlib import Path

from stella_builder.cdn import REGIONS, IndexedFile, RegionSnapshot, decode_cdn_index, encode_cdn_index
from stella_builder.manifest import ManifestEntry, ParsedManifest, ResolvedAssetState, parse_manifest
from stella_builder.worker_bundle import export_worker_bundle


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
    rewritten_main = (plat_dir / "manifests" / "ss_and.mani").read_text(encoding="utf-8")
    assert "$BIN_DIFF_PATCH_INFO:1|2611261959|1|180|0" in rewritten_main
    assert f"icon-0.unity3d|{new_icon_md5}|{len(new_icon_payload)}|9999|0" in rewritten_main

    rewritten_patch = (plat_dir / "manifests" / "p_1_m.ss_and.mani").read_text(encoding="utf-8")
    assert "p_1_u.icon-0.unity3d" not in rewritten_patch
    assert "p_1_n.other.unity3d" in rewritten_patch

    decoded_meta = decode_cdn_index((plat_dir / "meta" / "and.html").read_bytes(), REGIONS["cn"].index_key)
    assert decoded_meta["ss_and.mani"].checksum == hashlib.md5(rewritten_main.encode("utf-8")).hexdigest()
    assert decoded_meta["p_1_m.ss_and.mani"].checksum == hashlib.md5(rewritten_patch.encode("utf-8")).hexdigest()
    assert decoded_meta["icon-0.unity3d"].checksum == new_icon_md5
    assert decoded_meta["other.unity3d"].checksum == off_other_md5

    wm = json.loads((plat_dir / "worker-manifest.json").read_text(encoding="utf-8"))
    assert wm["mode"] == "prerendered-full"
    assert wm["routes"]["icon-0.unity3d"]["r2Key"] == "data/full/icon-0.unity3d"
    assert (plat_dir / "data" / "full" / "icon-0.unity3d").read_bytes() == new_icon_payload

    flat_dir = out_dir / "and-flat"
    assert (flat_dir / "worker-manifest.json").is_file()
    assert (flat_dir / "meta--and.html").read_bytes() == (plat_dir / "meta" / "and.html").read_bytes()
    assert (flat_dir / "manifest--ss_and.mani").read_text(encoding="utf-8") == rewritten_main
    assert (flat_dir / "icon-0.unity3d").read_bytes() == new_icon_payload
