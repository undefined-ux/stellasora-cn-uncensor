"""Packager emitting SQLite `routes.db`, `proxy-routes.json`, and optional offline release files."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any

from .cdn import PLATFORMS, REGIONS, RegionSnapshot
from .classifier import BundlePlan
from .db import build_recipe_json, write_routes_db
from .verifier import VerificationResult


@dataclass
class CdnFileRef:
    region: str
    cdn_filename: str
    folder: str
    request_path: str  # e.g. /res/win/<folder>/<cdn_filename>
    url: str
    md5: str
    size: int
    crc: str
    direct_static: bool  # True if single CDN file directly equals latest bytes (no U bsdiff steps)


@dataclass
class BuiltTargetRecord:
    name: str
    family: str
    layer: str
    action: str  # 'alias' | 'local' | 'delta'
    strategy: str  # 'patch_textures' | 'rewrite_l2d_cen' | 'reuse_foreign'
    request_path: str  # logical path: /res/<plat>/<name>
    cn_ref: CdnFileRef | None
    foreign_ref: CdnFileRef | None
    official_md5: str
    official_sha256: str
    official_size: int
    official_crc: str
    post_md5: str
    post_sha256: str
    post_size: int
    post_crc: str
    local_rel_path: str | None  # e.g. 'overlays/icon-0.unity3d' or 'deltas/icon-0.unity3d.sspatch', None for pure alias
    plan: BundlePlan
    verification: VerificationResult
    delta_size: int = 0
    delta_sha256: str = ""
    base_chain: list[dict[str, str]] | None = None  # ordered CDN steps to reconstruct delta base on device


def resolve_cdn_base_chain(snapshot: RegionSnapshot, name: str) -> list[dict[str, str]]:
    """
    Build the exact ordered list of CDN downloads needed to reconstruct `name` at its latest
    state in `snapshot`:
      - `op == "BASE"`: download base file directly
      - `op == "N"`: download full replacement patch file `p_k_n.<name>`
      - `op == "U"`: download BSDIFF40 patch file `p_k_u.<name>` and apply to current bytes
    """
    state = snapshot.assets[name]
    cfg = REGIONS[snapshot.region]
    plat_code = PLATFORMS[snapshot.platform][0]

    def step_dict(op: str, cdn_fname: str, target_md5: str) -> dict[str, str]:
        idx_entry = snapshot.index[cdn_fname]
        url = f"{cfg.base_url}/res/{plat_code}/{idx_entry.folder}/{cdn_fname}"
        return {
            "op": op,
            "region": snapshot.region,
            "file": cdn_fname,
            "url": url,
            "md5": idx_entry.checksum,
            "targetMd5": target_md5,
        }

    steps = state.patch_steps
    chain: list[dict[str, str]] = []
    if steps and steps[0].op == "N":
        chain.append(step_dict("N", steps[0].patch_filename, steps[0].target_md5))
        rest = steps[1:]
    else:
        base_md5 = state.base_entry.md5 if state.base_entry else snapshot.index[name].checksum
        chain.append(step_dict("BASE", name, base_md5))
        rest = steps

    for st in rest:
        chain.append(step_dict(st.op, st.patch_filename, st.target_md5))
    return chain


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def resolve_cdn_file_ref(snapshot: RegionSnapshot, name: str) -> CdnFileRef | None:
    """
    Resolve the CDN file reference for `name` in `snapshot`.
    `direct_static=True` means a single CDN URL serves the exact latest bytes (no `U` bsdiff steps).
    """
    state = snapshot.assets.get(name)
    if state is None:
        return None
    steps = state.patch_steps
    direct_static = False
    if not steps:
        cdn_fname = name
        direct_static = True
    elif len(steps) == 1 and steps[0].op == "N":
        cdn_fname = steps[0].patch_filename
        direct_static = True
    else:
        # Base or last 'N' file exists, but latest bytes require applying 'U' bsdiff steps.
        cdn_fname = steps[0].patch_filename if steps[0].op == "N" else name
        direct_static = False

    idx_entry = snapshot.index.get(cdn_fname)
    if idx_entry is None:
        return None
    if direct_static and idx_entry.checksum and idx_entry.checksum != state.latest_entry.md5:
        direct_static = False

    cfg = REGIONS[snapshot.region]
    plat_code = PLATFORMS[snapshot.platform][0]
    req_path = f"/res/{plat_code}/{idx_entry.folder}/{cdn_fname}"
    url = f"{cfg.base_url}{req_path}"
    return CdnFileRef(
        region=snapshot.region,
        cdn_filename=cdn_fname,
        folder=idx_entry.folder,
        request_path=req_path,
        url=url,
        md5=state.latest_entry.md5,
        size=state.latest_entry.size,
        crc=state.latest_entry.crc,
        direct_static=direct_static,
    )


def write_release_outputs(
    out_dir: Path,
    mode: str,  # 'proxy' | 'full-pack'
    cn_snapshot: RegionSnapshot,
    foreign_snapshot: RegionSnapshot,
    built_targets: list[BuiltTargetRecord],
    skipped_plans: list[BundlePlan],
    legacy_checks: list[dict[str, Any]] | None = None,
) -> dict[str, Path]:
    """
    Write build outputs into `out_dir`:
    - Always writes:
      - `routes.db`: SQLite database mapping request paths -> reverse-proxy target paths/URLs + manifest metadata
      - `proxy-routes.json`: JSON mirror of the routing table
      - `build-report.json`: complete audit trail, exceptions, and verification records
    - When `mode == "full-pack"`, also writes `xtlr-uncensor`-compatible offline package metadata:
      - `data/game_version.txt`, `data/manifest.tsv`, `data/restore-profile.json`
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    sorted_targets = sorted(built_targets, key=lambda t: (t.name, t.layer))
    game_ver = cn_snapshot.latest_manifest.game_ver or cn_snapshot.base_manifest.game_ver

    # 1. Build SQLite rows + JSON routing table
    db_rows: list[dict[str, Any]] = []
    routes_map: dict[str, Any] = {}
    alias_count = 0
    local_count = 0
    delta_count = 0

    for t in sorted_targets:
        cn_req_path = t.cn_ref.request_path if t.cn_ref else t.request_path
        cn_url = t.cn_ref.url if t.cn_ref else ""
        foreign_url = t.foreign_ref.url if t.foreign_ref else ""

        if t.action == "alias":
            assert t.foreign_ref is not None
            alias_count += 1
            proxy_target = t.foreign_ref.url
            routes_map[t.name] = {
                "action": "alias",
                "family": t.family,
                "layer": t.layer,
                "requestPath": t.request_path,
                "cnRequestPath": cn_req_path,
                "proxyTarget": proxy_target,
                "official": {"md5": t.official_md5, "size": t.official_size, "crc": t.official_crc},
                "target": {
                    "region": t.foreign_ref.region,
                    "cdnFile": t.foreign_ref.cdn_filename,
                    "folder": t.foreign_ref.folder,
                    "url": t.foreign_ref.url,
                    "md5": t.foreign_ref.md5,
                    "size": t.foreign_ref.size,
                    "crc": t.foreign_ref.crc,
                },
            }
            recipe_str = build_recipe_json(t.strategy, t.plan.authorized_slices)
        elif t.action == "delta":
            assert t.local_rel_path is not None
            delta_count += 1
            proxy_target = t.local_rel_path
            routes_map[t.name] = {
                "action": "delta",
                "strategy": t.strategy,
                "family": t.family,
                "layer": t.layer,
                "requestPath": t.request_path,
                "cnRequestPath": cn_req_path,
                "proxyTarget": proxy_target,
                "official": {"md5": t.official_md5, "size": t.official_size, "crc": t.official_crc},
                "delta": {
                    "patchPath": t.local_rel_path,
                    "patchSize": t.delta_size,
                    "patchSha256": t.delta_sha256,
                    "baseChain": t.base_chain or [],
                },
                "target": {
                    "md5": t.post_md5,
                    "sha256": t.post_sha256,
                    "size": t.post_size,
                    "crc": t.post_crc,
                },
            }
            recipe_str = json.dumps(
                {
                    "op": "sspatch1",
                    "strategy": t.strategy,
                    "patchSize": t.delta_size,
                    "patchSha256": t.delta_sha256,
                    "baseChain": t.base_chain or [],
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
        else:
            assert t.local_rel_path is not None
            local_count += 1
            proxy_target = t.local_rel_path
            routes_map[t.name] = {
                "action": "local",
                "strategy": t.strategy,
                "family": t.family,
                "layer": t.layer,
                "requestPath": t.request_path,
                "cnRequestPath": cn_req_path,
                "proxyTarget": proxy_target,
                "official": {"md5": t.official_md5, "size": t.official_size, "crc": t.official_crc},
                "target": {
                    "localPath": t.local_rel_path,
                    "md5": t.post_md5,
                    "sha256": t.post_sha256,
                    "size": t.post_size,
                    "crc": t.post_crc,
                },
            }
            recipe_str = build_recipe_json(t.strategy, t.plan.authorized_slices)

        db_rows.append(
            {
                "filename": t.name,
                "platform": cn_snapshot.platform,
                "family": t.family,
                "layer": t.layer,
                "action": t.action,
                "strategy": t.strategy,
                "request_path": t.request_path,
                "cn_request_path": cn_req_path,
                "proxy_target": proxy_target,
                "cn_upstream_url": cn_url,
                "foreign_upstream_url": foreign_url,
                "official_md5": t.official_md5,
                "official_size": t.official_size,
                "official_crc": t.official_crc,
                "target_md5": t.post_md5,
                "target_sha256": t.post_sha256,
                "target_size": t.post_size,
                "target_crc": t.post_crc,
                "recipe_json": recipe_str,
                "exceptions_json": json.dumps([asdict(e) for e in t.plan.exceptions], ensure_ascii=False, separators=(",", ":")),
            }
        )

    db_meta = {
        "schema_version": "1",
        "mode": mode,
        "platform": cn_snapshot.platform,
        "cn_game_ver": game_ver,
        "cn_base_res_ver": cn_snapshot.base_manifest.res_ver,
        "cn_latest_res_ver": cn_snapshot.latest_manifest.res_ver,
        "cn_patch_count": str(cn_snapshot.base_manifest.bin_diff_patch_ver),
        "foreign_region": foreign_snapshot.region,
        "foreign_latest_res_ver": foreign_snapshot.latest_manifest.res_ver,
        "built_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    db_path = write_routes_db(out_dir / "routes.db", db_meta, db_rows)

    proxy_routes = {
        "schema": 1,
        "mode": mode,
        "platform": cn_snapshot.platform,
        "dbPath": "routes.db",
        "cn": {
            "gameVersion": game_ver,
            "baseResVer": cn_snapshot.base_manifest.res_ver,
            "latestResVer": cn_snapshot.latest_manifest.res_ver,
            "patchCount": cn_snapshot.base_manifest.bin_diff_patch_ver,
        },
        "foreign": {
            "region": foreign_snapshot.region,
            "gameVersion": foreign_snapshot.latest_manifest.game_ver,
            "baseResVer": foreign_snapshot.base_manifest.res_ver,
            "latestResVer": foreign_snapshot.latest_manifest.res_ver,
            "patchCount": foreign_snapshot.base_manifest.bin_diff_patch_ver,
        },
        "summary": {
            "totalRoutes": len(sorted_targets),
            "aliasCount": alias_count,
            "deltaCount": delta_count,
            "localOverlayCount": local_count,
        },
        "routes": routes_map,
    }
    routes_path = out_dir / "proxy-routes.json"
    routes_path.write_text(json.dumps(proxy_routes, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")

    written: dict[str, Path] = {"routes_db": db_path, "proxy_routes": routes_path}

    # 2. Optional full-pack xtlr-uncensor metadata
    if mode == "full-pack":
        data_dir = out_dir / "data"
        (data_dir / "full").mkdir(parents=True, exist_ok=True)

        version_path = data_dir / "game_version.txt"
        version_path.write_text(f"GAME_VER={game_ver}\n", encoding="utf-8", newline="\n")

        tsv_lines = [
            f"full\t{t.name}\t{t.layer}\t{t.official_md5}\t{t.post_md5}\t{t.name}"
            for t in sorted_targets
        ]
        manifest_bytes = ("\n".join(tsv_lines) + ("\n" if tsv_lines else "")).encode("utf-8")
        manifest_path = data_dir / "manifest.tsv"
        manifest_path.write_bytes(manifest_bytes)
        manifest_sha256 = _sha256_bytes(manifest_bytes)

        _, main_mani_name, _ = PLATFORMS[cn_snapshot.platform]
        ir_rel = (
            "xtlr_Data/StreamingAssets/InstallResource/install_resource_manifest.mani"
            if cn_snapshot.platform == "win"
            else f"InstallResource/{main_mani_name}"
        )
        ps_rel = f"Persistent_Store/{main_mani_name}"

        targets_json = [
            {
                "layer": t.layer,
                "name": t.name,
                "official": {
                    "exists": True,
                    "md5": t.official_md5,
                    "sha256": t.official_sha256,
                    "size": t.official_size,
                },
                "post": {
                    "file": t.name,
                    "md5": t.post_md5,
                    "sha256": t.post_sha256,
                    "size": t.post_size,
                },
            }
            for t in sorted_targets
        ]
        ledger_payload = json.dumps(targets_json, sort_keys=True, separators=(",", ":")).encode("utf-8")
        profile = {
            "schema": 1,
            "product": "xingta-switch",
            "region": "cn",
            "platform": cn_snapshot.platform,
            "gameVersion": game_ver,
            "manifestSha256": manifest_sha256,
            "ledgerSha256": _sha256_bytes(ledger_payload),
            "baselineSha256": cn_snapshot.base_manifest.sha256,
            "authorities": {
                "IR": {
                    "relativePath": ir_rel,
                    "sourceSha256": cn_snapshot.base_manifest.sha256,
                    "sourceVersion": {
                        "RES_VER": cn_snapshot.base_manifest.res_ver,
                        "CLIENT_VER": cn_snapshot.base_manifest.client_ver,
                        "GAME_VER": cn_snapshot.base_manifest.game_ver,
                    },
                },
                "PS": {
                    "relativePath": ps_rel,
                    "sourceSha256": cn_snapshot.latest_manifest.sha256,
                    "sourceVersion": {
                        "RES_VER": cn_snapshot.latest_manifest.res_ver,
                        "CLIENT_VER": cn_snapshot.latest_manifest.client_ver,
                        "GAME_VER": cn_snapshot.latest_manifest.game_ver,
                    },
                },
            },
            "targets": targets_json,
            "legacyChecks": legacy_checks or [],
        }
        profile_path = data_dir / "restore-profile.json"
        profile_path.write_text(json.dumps(profile, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        written.update({"game_version": version_path, "manifest": manifest_path, "restore_profile": profile_path})

    # 3. build-report.json
    by_family: dict[str, int] = {}
    by_action: dict[str, int] = {}
    by_strategy: dict[str, int] = {}
    by_layer: dict[str, int] = {}
    total_patched_textures = 0
    total_local_bytes = 0
    total_delta_bytes = 0
    total_aliased_bytes = 0
    all_exceptions: list[dict[str, Any]] = []
    for t in sorted_targets:
        by_family[t.family] = by_family.get(t.family, 0) + 1
        by_action[t.action] = by_action.get(t.action, 0) + 1
        by_strategy[t.strategy] = by_strategy.get(t.strategy, 0) + 1
        by_layer[t.layer] = by_layer.get(t.layer, 0) + 1
        total_patched_textures += len(t.plan.authorized_slices)
        if t.action == "alias":
            total_aliased_bytes += t.post_size
        elif t.action == "delta":
            total_delta_bytes += t.delta_size
        else:
            total_local_bytes += t.post_size
        for ex in t.plan.exceptions:
            all_exceptions.append({"bundle": t.name, **asdict(ex)})
    for sp in skipped_plans:
        for ex in sp.exceptions:
            all_exceptions.append({"bundle": sp.name, "skipped": True, **asdict(ex)})

    report = {
        "mode": mode,
        "platform": cn_snapshot.platform,
        "cn": {
            "gameVersion": game_ver,
            "baseResVer": cn_snapshot.base_manifest.res_ver,
            "latestResVer": cn_snapshot.latest_manifest.res_ver,
            "patchCount": cn_snapshot.base_manifest.bin_diff_patch_ver,
            "totalManifestAssets": len(cn_snapshot.assets),
        },
        "foreign": {
            "region": foreign_snapshot.region,
            "gameVersion": foreign_snapshot.latest_manifest.game_ver,
            "baseResVer": foreign_snapshot.base_manifest.res_ver,
            "latestResVer": foreign_snapshot.latest_manifest.res_ver,
            "patchCount": foreign_snapshot.base_manifest.bin_diff_patch_ver,
            "totalManifestAssets": len(foreign_snapshot.assets),
        },
        "summary": {
            "totalTargets": len(sorted_targets),
            "skippedCandidates": len(skipped_plans),
            "byAction": by_action,
            "byLayer": by_layer,
            "byStrategy": by_strategy,
            "byFamily": by_family,
            "totalPatchedTextures": total_patched_textures,
            "totalLocalOverlayBytes": total_local_bytes,
            "totalDeltaPatchBytes": total_delta_bytes,
            "totalAliasedForeignBytes": total_aliased_bytes,
            "exceptionCount": len(all_exceptions),
            "allVerificationsPassed": all(t.verification.passed for t in sorted_targets),
        },
        "exceptions": all_exceptions,
        "targets": [
            {
                "name": t.name,
                "family": t.family,
                "layer": t.layer,
                "action": t.action,
                "strategy": t.strategy,
                "reason": t.plan.reason,
                "requestPath": t.request_path,
                "cnRequestPath": t.cn_ref.request_path if t.cn_ref else t.request_path,
                "proxyTarget": t.foreign_ref.url if (t.action == "alias" and t.foreign_ref) else t.local_rel_path,
                "official": {
                    "md5": t.official_md5,
                    "sha256": t.official_sha256,
                    "size": t.official_size,
                    "crc": t.official_crc,
                },
                "post": {
                    "md5": t.post_md5,
                    "sha256": t.post_sha256,
                    "size": t.post_size,
                    "crc": t.post_crc,
                },
                "stats": t.plan.stats,
                "authorizedSlices": [asdict(s) for s in t.plan.authorized_slices],
                "exceptions": [asdict(e) for e in t.plan.exceptions],
                "verification": asdict(t.verification),
            }
            for t in sorted_targets
        ],
        "skipped": [
            {
                "name": sp.name,
                "family": sp.family,
                "layer": sp.layer,
                "reason": sp.reason,
                "stats": sp.stats,
                "exceptions": [asdict(e) for e in sp.exceptions],
            }
            for sp in sorted(skipped_plans, key=lambda x: x.name)
        ],
    }
    report_path = out_dir / "build-report.json"
    report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    written["report"] = report_path
    return written
