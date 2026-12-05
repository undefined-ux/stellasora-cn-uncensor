from __future__ import annotations

import hashlib
import json
from pathlib import Path
import struct
import zipfile

from stella_builder.cdn import IndexedFile, RegionSnapshot
from stella_builder.db import write_routes_db
from stella_builder.manifest import ManifestEntry, ParsedManifest, PatchFileRecord, ResolvedAssetState
from stella_builder.pipeline import CandidateAsset, ScanResult
from stella_builder.release_tools import evaluate_update, package_release_artifacts, write_github_outputs
from stella_builder.surgical_delta import SSPATCH_MAGIC


def _make_scan(
    cn_game_ver: str = "2.1.1",
    cn_res_ver: str = "2611261959",
    cn_patches: int = 11,
    intl_res_ver: str = "2611251726",
    intl_patches: int = 9,
    cn_md5: str = "a" * 32,
    intl_md5: str = "b" * 32,
) -> ScanResult:
    cn_entry = ManifestEntry(name="icon-0.unity3d", md5=cn_md5, size=100, crc="111")
    intl_entry = ManifestEntry(name="icon-0.unity3d", md5=intl_md5, size=100, crc="222")
    cn_state = ResolvedAssetState(
        name="icon-0.unity3d",
        layer="PS",
        base_entry=cn_entry,
        latest_entry=cn_entry,
        patch_steps=[
            PatchFileRecord(
                patch_version=1,
                op="U",
                patch_filename="p_1_u.icon-0.unity3d",
                target_name="icon-0.unity3d",
                patch_md5="9" * 32,
                patch_size=10,
                target_md5=cn_md5,
            )
        ],
    )
    intl_state = ResolvedAssetState(
        name="icon-0.unity3d",
        layer="IR",
        base_entry=intl_entry,
        latest_entry=intl_entry,
        patch_steps=[],
    )
    cn_mani = ParsedManifest(
        headers={
            "RES_VER": cn_res_ver,
            "CLIENT_VER": "2.1.1",
            "GAME_VER": cn_game_ver,
            "BIN_DIFF_PATCH_VER": str(cn_patches),
        },
        patch_files=[],
        entries={"icon-0.unity3d": cn_entry},
        raw_bytes=b"cn-mani",
    )
    intl_mani = ParsedManifest(
        headers={
            "RES_VER": intl_res_ver,
            "CLIENT_VER": "2.1.1",
            "GAME_VER": cn_game_ver,
            "BIN_DIFF_PATCH_VER": str(intl_patches),
        },
        patch_files=[],
        entries={"icon-0.unity3d": intl_entry},
        raw_bytes=b"intl-mani",
    )
    cn_snap = RegionSnapshot(
        region="cn",
        platform="and",
        index={"icon-0.unity3d": IndexedFile("icon-0.unity3d", "100/" + "c" * 32, cn_md5)},
        base_manifest=cn_mani,
        latest_manifest=cn_mani,
        assets={"icon-0.unity3d": cn_state},
    )
    intl_snap = RegionSnapshot(
        region="intl",
        platform="and",
        index={"icon-0.unity3d": IndexedFile("icon-0.unity3d", "100/" + "d" * 32, intl_md5)},
        base_manifest=intl_mani,
        latest_manifest=intl_mani,
        assets={"icon-0.unity3d": intl_state},
    )
    return ScanResult(
        platform="and",
        cn_snapshot=cn_snap,
        foreign_snapshot=intl_snap,
        candidates=[
            CandidateAsset(
                name="icon-0.unity3d",
                family="icon",
                layer="PS",
                cn_state=cn_state,
                foreign_state=intl_state,
            )
        ],
        non_art_diffs=["misc.unity3d"],
        cn_only_art=[],
    )


def test_evaluate_update_detects_first_unchanged_and_changes(tmp_path: Path) -> None:
    scan1 = _make_scan()

    # 1. No previous release -> needs_update=True
    r1 = evaluate_update(scan1, prev_meta=None)
    assert r1["needs_update"] is True
    assert r1["reason"] == "no_previous_release"
    assert r1["tag"] == "patch-and-v2.1.1-cn2611261959-intl2611251726"

    prev_meta = {
        "tag": r1["tag"],
        "cn": r1["cn"],
        "foreign": r1["foreign"],
        "candidates_sha256": r1["candidates_sha256"],
    }

    # 2. Exact same snapshot -> up_to_date
    r2 = evaluate_update(scan1, prev_meta=prev_meta)
    assert r2["needs_update"] is False
    assert r2["reason"] == "up_to_date"

    # 3. Force rebuild -> needs_update=True keeping same tag
    r3 = evaluate_update(scan1, prev_meta=prev_meta, force=True)
    assert r3["needs_update"] is True
    assert r3["reason"] == "forced"
    assert r3["tag"] == r1["tag"]

    # 4. CN res_ver bumped -> new tag & needs_update=True
    scan_cn_bumped = _make_scan(cn_res_ver="2612021800", cn_patches=12)
    r4 = evaluate_update(scan_cn_bumped, prev_meta=prev_meta)
    assert r4["needs_update"] is True
    assert "cn.latest_res_ver" in r4["changed_fields"]
    assert r4["tag"] == "patch-and-v2.1.1-cn2612021800-intl2611251726"

    # 5. Same res_ver but candidate hash changed -> disambiguates tag suffix
    scan_hash_changed = _make_scan(cn_md5="e" * 32)
    r5 = evaluate_update(scan_hash_changed, prev_meta=prev_meta)
    assert r5["needs_update"] is True
    assert r5["changed_fields"] == ["candidates_sha256"]
    assert r5["tag"] == f"{r1['tag']}-{r5['candidates_sha256'][:8]}"

    # 6. Legacy/missing worker-manifest triggers rebuild even when CDN is unchanged (without changing patch tag)
    r_worker_old = evaluate_update(
        scan1,
        prev_meta=prev_meta,
        prev_worker_manifest={"schema": 1, "manifests": ["ss_and.mani"], "routes": {}},
        require_worker_schema=True,
    )
    assert r_worker_old["needs_update"] is True
    assert r_worker_old["changed_fields"] == ["worker_manifest_format"]
    assert r_worker_old["tag"] == r1["tag"]

    current_worker = {
        "schema": 2,
        "cn": {"latestResVer": r1["cn"]["latest_res_ver"]},
        "foreign": {"latestResVer": r1["foreign"]["latest_res_ver"]},
        "metaFile": {"r2Key": "meta/a--and.html", "flatName": "meta--a--and.html"},
        "manifests": ["ss_and.mani"],
        "manifestFiles": {"ss_and.mani": {"r2Key": "manifests/b--ss_and.mani", "flatName": "manifest--b--ss_and.mani"}},
        "folderIndex": {
            "shards": 32,
            "hash": "fnv1a32",
            "rev": "123456789abc",
            "r2Prefix": "folders",
            "flatPrefix": "cn-folders--123456789abc--",
        },
        "routes": {"icon-0.unity3d": {"r2Key": "data/full/c--icon-0.unity3d", "flatName": "asset--c--icon-0.unity3d"}},
    }
    r_worker_ok = evaluate_update(
        scan1,
        prev_meta=prev_meta,
        prev_worker_manifest=current_worker,
        require_worker_schema=True,
    )
    assert r_worker_ok["needs_update"] is False
    assert r_worker_ok["reason"] == "up_to_date"

    # 6b. GitHub migrated to v2, but configured R2 is still missing/legacy -> triggers rebuild to catch up R2
    r_r2_lag = evaluate_update(
        scan1,
        prev_meta=prev_meta,
        prev_worker_manifest=current_worker,
        require_worker_schema=True,
        prev_r2_worker_manifest=None,
        require_r2_worker_schema=True,
    )
    assert r_r2_lag["needs_update"] is True
    assert r_r2_lag["changed_fields"] == ["r2_worker_manifest_format"]
    assert r_r2_lag["tag"] == r1["tag"]

    r_both_ok = evaluate_update(
        scan1,
        prev_meta=prev_meta,
        prev_worker_manifest=current_worker,
        require_worker_schema=True,
        prev_r2_worker_manifest=current_worker,
        require_r2_worker_schema=True,
    )
    assert r_both_ok["needs_update"] is False
    assert r_both_ok["reason"] == "up_to_date"

    # 7. GitHub Actions $GITHUB_OUTPUT writer
    gh_out = tmp_path / "github_output.txt"
    write_github_outputs(r4, gh_out)
    text = gh_out.read_text(encoding="utf-8")
    assert "needs_update=true\n" in text
    assert f"tag={r4['tag']}\n" in text
    assert f"candidates_sha256={r4['candidates_sha256']}\n" in text


def test_package_release_artifacts_creates_diff_and_full_bundles(tmp_path: Path) -> None:
    diff_dir = tmp_path / "diff"
    full_dir = tmp_path / "full"
    release_dir = tmp_path / "release"

    target_payload = b"fake-android-unityfs-payload"
    target_md5 = hashlib.md5(target_payload).hexdigest()
    target_sha = hashlib.sha256(target_payload).hexdigest()
    off_md5 = "a" * 32

    # Prepare synthetic diff build directory (proxy-delta)
    (diff_dir / "deltas").mkdir(parents=True)
    sspatch_header = SSPATCH_MAGIC + struct.pack(">Q", len(target_payload)) + bytes.fromhex(off_md5) + bytes.fromhex(target_md5)
    (diff_dir / "deltas" / "icon-0.unity3d.sspatch").write_bytes(sspatch_header + b"\x00\x00\x00\x00")
    write_routes_db(
        diff_dir / "routes.db",
        {"schema_version": "1", "mode": "proxy-delta", "platform": "and", "cn_game_ver": "2.1.1"},
        [
            {
                "filename": "icon-0.unity3d",
                "platform": "and",
                "family": "icon",
                "layer": "PS",
                "action": "delta",
                "strategy": "patch_textures",
                "request_path": "/res/and/icon-0.unity3d",
                "cn_request_path": "/res/and/100/aaaa/icon-0.unity3d",
                "proxy_target": "deltas/icon-0.unity3d.sspatch",
                "cn_upstream_url": "https://nova-static.yostar.cn/res/and/100/aaaa/icon-0.unity3d",
                "foreign_upstream_url": "https://nova-static.stargazer-games.com/res/and/100/bbbb/icon-0.unity3d",
                "official_md5": off_md5,
                "official_size": 100,
                "official_crc": "",
                "target_md5": target_md5,
                "target_sha256": target_sha,
                "target_size": len(target_payload),
                "target_crc": "",
                "recipe_json": json.dumps({"op": "sspatch1", "baseChain": [{"op": "BASE", "url": "https://example.invalid/base"}]}),
                "exceptions_json": "[]",
            }
        ],
    )
    (diff_dir / "proxy-routes.json").write_text(json.dumps({"routes": {"icon-0.unity3d": {}}}), encoding="utf-8")
    common_cn = {
        "gameVersion": "2.1.1",
        "baseResVer": "2610161355",
        "latestResVer": "2611261959",
        "patchCount": 11,
        "totalManifestAssets": 21718,
    }
    common_foreign = {
        "region": "intl",
        "gameVersion": "2.1.1",
        "baseResVer": "2610161408",
        "latestResVer": "2611251726",
        "patchCount": 9,
        "totalManifestAssets": 21948,
    }
    (diff_dir / "build-report.json").write_text(
        json.dumps(
            {
                "mode": "proxy-delta",
                "platform": "and",
                "cn": common_cn,
                "foreign": common_foreign,
                "summary": {
                    "totalTargets": 1,
                    "skippedCandidates": 0,
                    "byAction": {"delta": 1},
                    "byLayer": {"PS": 1},
                    "byStrategy": {"patch_textures": 1},
                    "byFamily": {"icon": 1},
                    "totalPatchedTextures": 1,
                    "totalLocalOverlayBytes": 0,
                    "totalDeltaPatchBytes": 52,
                    "totalAliasedForeignBytes": 0,
                    "exceptionCount": 0,
                    "allVerificationsPassed": True,
                },
                "targets": [{"name": "icon-0.unity3d", "official": {"md5": off_md5}, "post": {"md5": target_md5}}],
            }
        ),
        encoding="utf-8",
    )

    # Prepare synthetic full build directory (full-pack)
    (full_dir / "data" / "full").mkdir(parents=True)
    (full_dir / "data" / "full" / "icon-0.unity3d").write_bytes(target_payload)
    manifest_bytes = f"full\ticon-0.unity3d\tPS\t{off_md5}\t{target_md5}\ticon-0.unity3d\n".encode("utf-8")
    (full_dir / "data" / "manifest.tsv").write_bytes(manifest_bytes)
    (full_dir / "data" / "game_version.txt").write_text("GAME_VER=2.1.1\n", encoding="utf-8")
    (full_dir / "data" / "restore-profile.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "gameVersion": "2.1.1",
                "manifestSha256": hashlib.sha256(manifest_bytes).hexdigest(),
                "targets": [
                    {
                        "layer": "PS",
                        "name": "icon-0.unity3d",
                        "official": {"exists": True, "md5": off_md5, "sha256": "b" * 64, "size": 100},
                        "post": {"file": "icon-0.unity3d", "md5": target_md5, "sha256": target_sha, "size": len(target_payload)},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    write_routes_db(
        full_dir / "routes.db",
        {"schema_version": "1", "mode": "full-pack", "platform": "and", "cn_game_ver": "2.1.1"},
        [
            {
                "filename": "icon-0.unity3d",
                "platform": "and",
                "family": "icon",
                "layer": "PS",
                "action": "local",
                "strategy": "patch_textures",
                "request_path": "/res/and/icon-0.unity3d",
                "cn_request_path": "/res/and/100/aaaa/icon-0.unity3d",
                "proxy_target": "data/full/icon-0.unity3d",
                "cn_upstream_url": "https://nova-static.yostar.cn/res/and/100/aaaa/icon-0.unity3d",
                "foreign_upstream_url": "https://nova-static.stargazer-games.com/res/and/100/bbbb/icon-0.unity3d",
                "official_md5": off_md5,
                "official_size": 100,
                "official_crc": "",
                "target_md5": target_md5,
                "target_sha256": target_sha,
                "target_size": len(target_payload),
                "target_crc": "",
                "recipe_json": '{"op":"patch_textures"}',
                "exceptions_json": "[]",
            }
        ],
    )
    (full_dir / "proxy-routes.json").write_text(json.dumps({"routes": {"icon-0.unity3d": {}}}), encoding="utf-8")
    (full_dir / "build-report.json").write_text(
        json.dumps(
            {
                "mode": "full-pack",
                "platform": "and",
                "cn": common_cn,
                "foreign": common_foreign,
                "summary": {
                    "totalTargets": 1,
                    "skippedCandidates": 0,
                    "byAction": {"local": 1},
                    "byLayer": {"PS": 1},
                    "byStrategy": {"patch_textures": 1},
                    "byFamily": {"icon": 1},
                    "totalPatchedTextures": 1,
                    "totalLocalOverlayBytes": len(target_payload),
                    "totalDeltaPatchBytes": 0,
                    "totalAliasedForeignBytes": 0,
                    "exceptionCount": 0,
                    "allVerificationsPassed": True,
                },
                "targets": [{"name": "icon-0.unity3d", "official": {"md5": off_md5}, "post": {"md5": target_md5}}],
            }
        ),
        encoding="utf-8",
    )

    result = package_release_artifacts(
        diff_dir=diff_dir,
        full_dir=full_dir,
        out_dir=release_dir,
        tag="patch-and-v2.1.1-cn2611261959-intl2611251726",
        candidates_sha256="f" * 64,
        verify=True,
    )
    assert result["tag"] == "patch-and-v2.1.1-cn2611261959-intl2611251726"

    diff_zip = release_dir / "stellasora-android-diff-v2.1.1-cn2611261959.zip"
    full_zip = release_dir / "stellasora-android-full-v2.1.1-cn2611261959.zip"
    assert diff_zip.is_file()
    assert full_zip.is_file()
    assert (release_dir / "routes-android-diff.db").is_file()
    assert (release_dir / "routes-android-full.db").is_file()
    assert (release_dir / "release-meta.json").is_file()
    assert (release_dir / "SHA256SUMS.txt").is_file()
    assert (release_dir / "release-notes.md").is_file()

    with zipfile.ZipFile(diff_zip) as zf:
        assert set(zf.namelist()) == {
            "routes.db",
            "proxy-routes.json",
            "build-report.json",
            "deltas/icon-0.unity3d.sspatch",
        }

    with zipfile.ZipFile(full_zip) as zf:
        assert set(zf.namelist()) == {
            "routes.db",
            "proxy-routes.json",
            "build-report.json",
            "data/game_version.txt",
            "data/manifest.tsv",
            "data/restore-profile.json",
            "data/full/icon-0.unity3d",
        }

    meta = json.loads((release_dir / "release-meta.json").read_text(encoding="utf-8"))
    assert meta["candidates_sha256"] == "f" * 64
    assert meta["cn"]["latest_res_ver"] == "2611261959"
    assert meta["foreign"]["latest_res_ver"] == "2611251726"

    sums = (release_dir / "SHA256SUMS.txt").read_text(encoding="utf-8")
    assert diff_zip.name in sums
    assert full_zip.name in sums
    assert "routes-android-diff.db" in sums
    assert "routes-android-full.db" in sums
    assert "release-meta.json" in sums
