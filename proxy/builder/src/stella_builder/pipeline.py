"""End-to-end build pipeline: CDN index -> manifest chain -> diff -> reconstruct -> alias/overlay -> DB & verify."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import fnmatch
import hashlib
import json
from pathlib import Path
from typing import Callable

from .cdn import PLATFORMS, CdnClient, RegionSnapshot
from .classifier import BuildPolicy, BundlePlan, analyze_bundle_pair, classify_bundle_family
from .db import read_routes_db
from .manifest import ResolvedAssetState
from .packager import BuiltTargetRecord, resolve_cdn_base_chain, resolve_cdn_file_ref, write_release_outputs
from .surgical_delta import SSPATCH_MAGIC, apply_sspatch1, build_sspatch1
from .unity_fs import (
    BundlePPtrSummary,
    compute_unity_bundle_crc32,
    export_texture_png,
    inspect_bundle_dependencies,
    inspect_bundle_pptrs,
    inspect_platform_manifest_rdeps,
    inspect_textures,
    patch_bundle_textures,
    rewrite_l2d_noncen_to_cen,
)
from .verifier import VerificationError, VerificationResult, verify_built_bundle, verify_cross_bundle_references


@dataclass(frozen=True)
class CandidateAsset:
    name: str
    family: str
    layer: str  # 'IR' or 'PS' (determined from CN manifest chain)
    cn_state: ResolvedAssetState
    foreign_state: ResolvedAssetState


@dataclass
class ScanResult:
    platform: str
    cn_snapshot: RegionSnapshot
    foreign_snapshot: RegionSnapshot
    candidates: list[CandidateAsset]
    non_art_diffs: list[str]
    cn_only_art: list[str]


def scan_candidates(
    cdn: CdnClient,
    platform: str,
    policy: BuildPolicy,
    only_patterns: list[str] | None = None,
    log: Callable[[str], None] = print,
) -> ScanResult:
    """Fetch CN and Foreign CDN indices + patch chains and compute all art-family diff candidates."""
    log(f"[1/4] Fetching CN ({platform}) and Foreign ({platform}) CDN indices & patch manifests...")
    cn_snap = cdn.fetch_snapshot("cn", platform)
    foreign_snap = cdn.fetch_snapshot("intl", platform)
    log(
        f"      CN: GAME_VER={cn_snap.latest_manifest.game_ver}, base RES_VER={cn_snap.base_manifest.res_ver}, "
        f"latest RES_VER={cn_snap.latest_manifest.res_ver} (patches={cn_snap.base_manifest.bin_diff_patch_ver}, "
        f"assets={len(cn_snap.assets)})"
    )
    log(
        f"      INTL: GAME_VER={foreign_snap.latest_manifest.game_ver}, base RES_VER={foreign_snap.base_manifest.res_ver}, "
        f"latest RES_VER={foreign_snap.latest_manifest.res_ver} (patches={foreign_snap.base_manifest.bin_diff_patch_ver}, "
        f"assets={len(foreign_snap.assets)})"
    )

    candidates: list[CandidateAsset] = []
    non_art_diffs: list[str] = []
    cn_only_art: list[str] = []

    for name, cn_state in sorted(cn_snap.assets.items()):
        family = classify_bundle_family(name)
        f_state = foreign_snap.assets.get(name)
        if f_state is None:
            if family is not None:
                cn_only_art.append(name)
            continue
        if cn_state.latest_entry.md5 == f_state.latest_entry.md5:
            continue
        if family is None:
            non_art_diffs.append(name)
            continue
        if policy.enabled_families is not None and family not in policy.enabled_families:
            continue
        if only_patterns and not any(fnmatch.fnmatch(name, pat) for pat in only_patterns):
            continue
        candidates.append(
            CandidateAsset(
                name=name,
                family=family,
                layer=cn_state.layer,
                cn_state=cn_state,
                foreign_state=f_state,
            )
        )

    log(
        f"[2/4] Found {len(candidates)} art diff candidates "
        f"(non-art diffs ignored: {len(non_art_diffs)}, CN-only art skipped: {len(cn_only_art)})"
    )
    return ScanResult(
        platform=platform,
        cn_snapshot=cn_snap,
        foreign_snapshot=foreign_snap,
        candidates=candidates,
        non_art_diffs=non_art_diffs,
        cn_only_art=cn_only_art,
    )


def _process_one_candidate(
    cdn: CdnClient,
    cn_snap: RegionSnapshot,
    foreign_snap: RegionSnapshot,
    cand: CandidateAsset,
    policy: BuildPolicy,
    mode: str,
    out_dir: Path,
    preview_dir: Path | None,
    run_negative_test: bool,
    foreign_based_bundles: set[str] | None = None,
) -> tuple[BuiltTargetRecord | None, BundlePlan, BundlePPtrSummary | None]:
    cn_bytes = cdn.fetch_latest_asset(cn_snap, cand.name)
    foreign_bytes = cdn.fetch_latest_asset(foreign_snap, cand.name)

    plat_code = PLATFORMS[cn_snap.platform][0]
    logical_req_path = f"/res/{plat_code}/{cand.name}"
    cn_ref = resolve_cdn_file_ref(cn_snap, cand.name)
    foreign_ref = resolve_cdn_file_ref(foreign_snap, cand.name)
    foreign_direct = bool(foreign_ref is not None and foreign_ref.direct_static)

    matched_foreign_deps: list[str] = []
    if foreign_based_bundles:
        for dep in inspect_bundle_dependencies(cn_bytes):
            dep_fn = dep if dep.endswith(".unity3d") else f"{dep}.unity3d"
            if dep_fn in foreign_based_bundles:
                matched_foreign_deps.append(dep_fn)

    plan, foreign_raw_by_pid = analyze_bundle_pair(
        name=cand.name,
        family=cand.family,
        layer=cand.layer,
        cn_bytes=cn_bytes,
        foreign_bytes=foreign_bytes,
        policy=policy,
        prefer_alias_when_safe=(mode == "proxy-delta"),
        foreign_direct_static=foreign_direct,
        foreign_base_dependencies=matched_foreign_deps or None,
    )

    if plan.strategy == "skip":
        return None, plan, None

    official_md5 = hashlib.md5(cn_bytes).hexdigest()
    official_sha256 = hashlib.sha256(cn_bytes).hexdigest()
    official_size = len(cn_bytes)
    official_crc = cand.cn_state.latest_entry.crc

    # Reverse-proxy alias path: for `reuse_foreign`, when Foreign CDN hosts the exact bytes at a
    # single direct URL (`direct_static=True`), do NOT process or write any local file — only record alias in DB!
    if mode in ("proxy", "proxy-delta") and plan.strategy == "reuse_foreign" and foreign_direct:
        assert foreign_ref is not None
        pptr_summary = inspect_bundle_pptrs(cand.name, foreign_bytes)
        verification = VerificationResult(
            bundle_name=cand.name,
            strategy="reuse_foreign",
            passed=True,
            decompressed_bytes_checked=0,
            authorized_bytes_changed=0,
            negative_test_passed=True,
            summary=f"Alias -> {foreign_ref.folder}/{foreign_ref.cdn_filename} ({foreign_ref.size:,} B, no local copy)",
        )
        record = BuiltTargetRecord(
            name=cand.name,
            family=cand.family,
            layer=cand.layer,
            action="alias",
            strategy=plan.strategy,
            request_path=logical_req_path,
            cn_ref=cn_ref,
            foreign_ref=foreign_ref,
            official_md5=official_md5,
            official_sha256=official_sha256,
            official_size=official_size,
            official_crc=official_crc,
            post_md5=foreign_ref.md5,
            post_sha256=hashlib.sha256(foreign_bytes).hexdigest(),
            post_size=foreign_ref.size,
            post_crc=foreign_ref.crc,
            local_rel_path=None,
            plan=plan,
            verification=verification,
        )
        return record, plan, pptr_summary

    # Synthesize target bundle bytes (using surgical block-preserving UnityFS repack!)
    if plan.strategy == "patch_textures":
        foreign_textures, _ = inspect_textures(foreign_bytes)
        by_name = {t.name: foreign_raw_by_pid[t.path_id] for t in foreign_textures}
        replacements = [(sl, by_name[sl.foreign_texture_name]) for sl in plan.authorized_slices]
        built_bytes = patch_bundle_textures(cn_bytes, replacements)
        delta_base_bytes = cn_bytes
        delta_base_snap = cn_snap
    elif plan.strategy == "rewrite_l2d_cen":
        built_bytes = rewrite_l2d_noncen_to_cen(foreign_bytes)
        delta_base_bytes = foreign_bytes
        delta_base_snap = foreign_snap
    elif plan.strategy == "reuse_foreign":
        built_bytes = foreign_bytes
        delta_base_bytes = foreign_bytes
        delta_base_snap = foreign_snap
    else:
        raise ValueError(f"Unknown build strategy: {plan.strategy!r}")

    if preview_dir is not None and plan.authorized_slices:
        bundle_prev = preview_dir / cand.name
        for sl in plan.authorized_slices:
            export_texture_png(cn_bytes, sl.texture_name, bundle_prev / f"{sl.texture_name}.cn.png")
            export_texture_png(foreign_bytes, sl.foreign_texture_name, bundle_prev / f"{sl.texture_name}.foreign.png")

    verification = verify_built_bundle(
        plan=plan,
        cn_bytes=cn_bytes,
        foreign_bytes=foreign_bytes,
        built_bytes=built_bytes,
        run_negative_test=run_negative_test,
    )
    pptr_summary = inspect_bundle_pptrs(cand.name, built_bytes)

    post_md5 = hashlib.md5(built_bytes).hexdigest()
    post_sha256 = hashlib.sha256(built_bytes).hexdigest()
    post_size = len(built_bytes)
    post_crc = (
        cand.foreign_state.latest_entry.crc
        if plan.strategy == "reuse_foreign" and cand.foreign_state.latest_entry.crc
        else str(compute_unity_bundle_crc32(built_bytes))
    )

    # Compact `proxy-delta` mode: emit tiny SSPATCH1 delta instead of full .unity3d overlay!
    if mode == "proxy-delta":
        patch_bytes = build_sspatch1(delta_base_bytes, built_bytes)
        # Strict round-trip verification: applying the SSPATCH1 to base_bytes MUST match built_bytes bit-for-bit!
        reconstructed = apply_sspatch1(delta_base_bytes, patch_bytes)
        if reconstructed != built_bytes:
            raise VerificationError(f"SSPATCH1 round-trip verification failed for {cand.name}")

        base_chain = resolve_cdn_base_chain(delta_base_snap, cand.name)
        rel_path = f"deltas/{cand.name}.sspatch"
        out_path = out_dir / rel_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
        tmp_path.write_bytes(patch_bytes)
        tmp_path.replace(out_path)

        disk_patch = out_path.read_bytes()
        delta_ver = VerificationResult(
            bundle_name=cand.name,
            strategy=plan.strategy,
            passed=True,
            decompressed_bytes_checked=verification.decompressed_bytes_checked,
            authorized_bytes_changed=verification.authorized_bytes_changed,
            negative_test_passed=verification.negative_test_passed,
            summary=f"SSPATCH1 {len(disk_patch):,} B (vs {post_size:,} B full, {len(base_chain)} base step(s)); {verification.summary}",
        )
        return (
            BuiltTargetRecord(
                name=cand.name,
                family=cand.family,
                layer=cand.layer,
                action="delta",
                strategy=plan.strategy,
                request_path=logical_req_path,
                cn_ref=cn_ref,
                foreign_ref=foreign_ref,
                official_md5=official_md5,
                official_sha256=official_sha256,
                official_size=official_size,
                official_crc=official_crc,
                post_md5=post_md5,
                post_sha256=post_sha256,
                post_size=post_size,
                post_crc=post_crc,
                local_rel_path=rel_path,
                plan=plan,
                verification=delta_ver,
                delta_size=len(disk_patch),
                delta_sha256=hashlib.sha256(disk_patch).hexdigest(),
                base_chain=base_chain,
            ),
            plan,
            pptr_summary,
        )

    rel_dir = Path("overlays") if mode == "proxy" else Path("data") / "full"
    local_rel = (rel_dir / cand.name).as_posix()
    out_path = out_dir / rel_dir / cand.name
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp_path.write_bytes(built_bytes)
    tmp_path.replace(out_path)

    disk_bytes = out_path.read_bytes()
    if len(disk_bytes) != len(built_bytes):
        raise VerificationError(f"Disk readback length mismatch for {cand.name}")

    record = BuiltTargetRecord(
        name=cand.name,
        family=cand.family,
        layer=cand.layer,
        action="local",
        strategy=plan.strategy,
        request_path=logical_req_path,
        cn_ref=cn_ref,
        foreign_ref=foreign_ref,
        official_md5=official_md5,
        official_sha256=official_sha256,
        official_size=official_size,
        official_crc=official_crc,
        post_md5=hashlib.md5(disk_bytes).hexdigest(),
        post_sha256=hashlib.sha256(disk_bytes).hexdigest(),
        post_size=len(disk_bytes),
        post_crc=post_crc,
        local_rel_path=local_rel,
        plan=plan,
        verification=verification,
    )
    return record, plan, pptr_summary


def run_build_pipeline(
    platform: str,
    out_dir: Path,
    cache_dir: Path,
    mode: str = "proxy",  # 'proxy' | 'proxy-delta' | 'full-pack'
    policy: BuildPolicy | None = None,
    only_patterns: list[str] | None = None,
    workers: int = 4,
    export_previews: bool = False,
    negative_test_mode: str = "first",  # 'none' | 'first' | 'all'
    log: Callable[[str], None] = print,
) -> dict[str, Path]:
    """Execute the full end-to-end build pipeline starting from CDN file lists."""
    if mode not in ("proxy", "proxy-delta", "full-pack"):
        raise ValueError(f"Unsupported mode: {mode!r}")
    policy = policy or BuildPolicy()
    cdn = CdnClient(cache_dir=cache_dir)
    scan = scan_candidates(cdn, platform, policy, only_patterns=only_patterns, log=log)

    out_dir.mkdir(parents=True, exist_ok=True)
    preview_dir = (out_dir / "previews") if export_previews else None

    built_targets: list[BuiltTargetRecord] = []
    skipped_plans: list[BundlePlan] = []
    target_pptrs: dict[str, BundlePPtrSummary] = {}
    foreign_based_bundles: set[str] = set()
    neg_tested_once = False

    # Process Live2D families first so dependent 2D/AVG/Disc bundles can see which L2D targets
    # switched to a Foreign-based SerializedFile (`rewrite_l2d_cen` / `reuse_foreign`) and stay
    # aligned on the same Foreign `m_PathID` space.
    l2d_families = {"char_l2d", "npc_l2d", "disc_l2d"}
    phase1 = [c for c in scan.candidates if c.family in l2d_families]
    phase2 = [c for c in scan.candidates if c.family not in l2d_families]
    total_cands = len(scan.candidates)
    first_neg_name = next(
        (c.name for c in phase2 if c.family in ("icon", "ui_gachacover_cover")),
        None,
    )

    log(f"[3/4] Processing {total_cands} candidates (mode={mode}, workers={workers}, phase1_l2d={len(phase1)}, phase2_rest={len(phase2)})...")

    done = 0

    def _record_result(cand: CandidateAsset, rec: BuiltTargetRecord | None, plan: BundlePlan, pptr: BundlePPtrSummary | None) -> None:
        nonlocal done, neg_tested_once
        done += 1
        if rec is not None:
            built_targets.append(rec)
            if pptr is not None:
                target_pptrs[rec.name] = pptr
            if rec.strategy in ("rewrite_l2d_cen", "reuse_foreign"):
                foreign_based_bundles.add(rec.name)
            if rec.verification.negative_test_passed and rec.strategy == "patch_textures":
                neg_tested_once = True
            tag = {"alias": "ALIAS ", "delta": "DELTA ", "local": "LOCAL "}[rec.action]
            log(
                f"      [{done}/{total_cands}] {tag} {cand.layer:2s} {cand.name:<38s} "
                f"({rec.strategy}, {rec.verification.summary})"
            )
        else:
            skipped_plans.append(plan)
            log(f"      [{done}/{total_cands}] SKIP   {cand.layer:2s} {cand.name:<38s} ({plan.reason})")

    def _run_phase(cands: list[CandidateAsset], known_foreign_deps: set[str] | None) -> None:
        if not cands:
            return
        if workers <= 1:
            for cand in cands:
                do_neg = negative_test_mode == "all" or (
                    negative_test_mode == "first" and not neg_tested_once and cand.family in ("icon", "ui_gachacover_cover")
                )
                rec, plan, pptr = _process_one_candidate(
                    cdn,
                    scan.cn_snapshot,
                    scan.foreign_snapshot,
                    cand,
                    policy,
                    mode,
                    out_dir,
                    preview_dir,
                    do_neg,
                    foreign_based_bundles=known_foreign_deps,
                )
                _record_result(cand, rec, plan, pptr)
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                fut_map = {
                    pool.submit(
                        _process_one_candidate,
                        cdn,
                        scan.cn_snapshot,
                        scan.foreign_snapshot,
                        cand,
                        policy,
                        mode,
                        out_dir,
                        preview_dir,
                        negative_test_mode == "all" or (negative_test_mode == "first" and cand.name == first_neg_name),
                        known_foreign_deps,
                    ): cand
                    for cand in cands
                }
                for fut in as_completed(fut_map):
                    cand = fut_map[fut]
                    rec, plan, pptr = fut.result()
                    _record_result(cand, rec, plan, pptr)

    _run_phase(phase1, None)
    _run_phase(phase2, set(foreign_based_bundles))

    # Cross-bundle PPtr integrity gate: verify EVERY cross-bundle PPtr targeting any built bundle
    # (including non-routed CN bundles that depend on a Foreign-based built bundle in `{plat}.unity3d`).
    extra_dep_pptrs: dict[str, BundlePPtrSummary] = {}
    plat_code = PLATFORMS[platform][0]
    manifest_bundle_name = f"{plat_code}.unity3d"
    if not only_patterns and manifest_bundle_name in scan.cn_snapshot.assets and foreign_based_bundles:
        manifest_bundle_bytes = cdn.fetch_latest_asset(scan.cn_snapshot, manifest_bundle_name)
        rdeps_map = inspect_platform_manifest_rdeps(manifest_bundle_bytes)
        built_names = set(target_pptrs.keys())
        unbuilt_dependents: set[str] = set()
        for f_name in foreign_based_bundles:
            for dep_fn in rdeps_map.get(f_name, ()):
                if dep_fn not in built_names and dep_fn in scan.cn_snapshot.assets:
                    unbuilt_dependents.add(dep_fn)
        for dep_fn in sorted(unbuilt_dependents):
            dep_bytes = cdn.fetch_latest_asset(scan.cn_snapshot, dep_fn)
            dep_pptr = inspect_bundle_pptrs(dep_fn, dep_bytes)
            if dep_pptr is not None:
                extra_dep_pptrs[dep_fn] = dep_pptr

    edges_checked, pptrs_checked = verify_cross_bundle_references(target_pptrs, extra_dep_pptrs)
    log(f"      Cross-bundle PPtr gate passed: {edges_checked} edge(s), {pptrs_checked:,} PPtr(s) verified (0 dangling).")

    log(f"[4/4] Writing routes.db, proxy-routes.json & build-report.json (mode={mode}) and verifying...")
    paths = write_release_outputs(
        out_dir=out_dir,
        mode=mode,
        cn_snapshot=scan.cn_snapshot,
        foreign_snapshot=scan.foreign_snapshot,
        built_targets=built_targets,
        skipped_plans=skipped_plans,
    )
    stats = verify_output_dir(out_dir)
    log(
        f"      DONE! Routes={stats['total_routes']} (alias={stats['alias_count']}, local={stats['local_count']}, "
        f"local_bytes={stats['local_bytes']:,}), skipped={len(skipped_plans)}. Verified at: {out_dir}"
    )
    return paths


def verify_output_dir(out_dir: Path) -> dict[str, int]:
    """
    Standalone readback verification of a build output directory:
    - Verifies SQLite `routes.db` (if present) and `proxy-routes.json` parity.
    - Checks every `local` overlay file's existence, size, MD5, SHA256, and Unity AssetBundle CRC32.
    - Ensures `alias` entries in `proxy` mode have NO local file in `overlays/`.
    - Verifies `data/restore-profile.json` + `data/manifest.tsv` + `data/full/*` if present.
    """
    db_path = out_dir / "routes.db"
    routes_path = out_dir / "proxy-routes.json"
    profile_path = out_dir / "data" / "restore-profile.json"
    if not db_path.is_file() and not routes_path.is_file() and not profile_path.is_file():
        raise VerificationError(f"No routes.db, proxy-routes.json, or data/restore-profile.json found in {out_dir}")

    alias_count = 0
    delta_count = 0
    local_count = 0
    local_bytes = 0

    if db_path.is_file():
        import struct

        meta, rows = read_routes_db(db_path)
        mode = meta.get("mode", "proxy")
        for r in rows:
            action = r["action"]
            name = r["filename"]
            if action == "alias":
                alias_count += 1
                if not r["proxy_target"].startswith("https://") or not r["target_md5"]:
                    raise VerificationError(f"DB alias row invalid for {name}")
                if mode in ("proxy", "proxy-delta") and (out_dir / "overlays" / name).exists():
                    raise VerificationError(f"Alias route {name} must not have a local file in overlays/")
            elif action == "delta":
                delta_count += 1
                fp = out_dir / r["proxy_target"]
                if not fp.is_file():
                    raise VerificationError(f"Missing SSPATCH1 delta file referenced by DB: {fp}")
                raw = fp.read_bytes()
                if len(raw) < 48 or raw[:8] != SSPATCH_MAGIC:
                    raise VerificationError(f"Invalid SSPATCH1 header on {fp}")
                hdr_size = struct.unpack(">Q", raw[8:16])[0]
                hdr_dst_md5 = raw[32:48].hex()
                if hdr_size != r["target_size"]:
                    raise VerificationError(f"SSPATCH1 target size mismatch on {fp}: {hdr_size} != {r['target_size']}")
                if hdr_dst_md5 != r["target_md5"]:
                    raise VerificationError(f"SSPATCH1 target MD5 mismatch on {fp}: {hdr_dst_md5} != {r['target_md5']}")
                recipe = json.loads(r["recipe_json"])
                if not recipe.get("baseChain"):
                    raise VerificationError(f"Delta route missing baseChain for {name}")
                local_bytes += len(raw)
            elif action == "local":
                local_count += 1
                fp = out_dir / r["proxy_target"]
                if not fp.is_file():
                    raise VerificationError(f"Missing local overlay file referenced by DB: {fp}")
                raw = fp.read_bytes()
                if len(raw) != r["target_size"]:
                    raise VerificationError(f"Size mismatch on {fp}: {len(raw)} != {r['target_size']}")
                if hashlib.md5(raw).hexdigest() != r["target_md5"]:
                    raise VerificationError(f"MD5 mismatch on {fp}")
                if hashlib.sha256(raw).hexdigest() != r["target_sha256"]:
                    raise VerificationError(f"SHA256 mismatch on {fp}")
                if r["target_crc"]:
                    actual_crc = str(compute_unity_bundle_crc32(raw))
                    if actual_crc != str(r["target_crc"]):
                        raise VerificationError(f"Unity CRC32 mismatch on {fp}: {actual_crc} != {r['target_crc']}")
                local_bytes += len(raw)
            else:
                raise VerificationError(f"Unknown DB route action {action!r} for {name}")

        if routes_path.is_file():
            pr = json.loads(routes_path.read_text(encoding="utf-8"))
            if len(pr.get("routes", {})) != len(rows):
                raise VerificationError("proxy-routes.json route count differs from routes.db")

    full_targets = 0
    full_bytes = 0
    if profile_path.is_file():
        data_dir = out_dir / "data"
        manifest_path = data_dir / "manifest.tsv"
        version_path = data_dir / "game_version.txt"
        full_dir = data_dir / "full"

        profile = json.loads(profile_path.read_text(encoding="utf-8"))
        manifest_bytes = manifest_path.read_bytes()
        actual_manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
        if actual_manifest_sha != profile["manifestSha256"]:
            raise VerificationError(
                f"manifest.tsv SHA256 mismatch: {actual_manifest_sha} != {profile['manifestSha256']}"
            )

        ver_lines = [
            ln.strip() for ln in version_path.read_text(encoding="utf-8").splitlines() if ln.strip().startswith("GAME_VER=")
        ]
        if len(ver_lines) != 1 or ver_lines[0][9:] != profile["gameVersion"]:
            raise VerificationError(f"game_version.txt mismatch against profile gameVersion={profile['gameVersion']}")

        tsv_rows: dict[tuple[str, str], list[str]] = {}
        for ln in manifest_bytes.decode("utf-8").splitlines():
            if not ln.strip():
                continue
            cols = ln.split("\t")
            if len(cols) != 6 or cols[0] != "full" or cols[2] not in ("IR", "PS"):
                raise VerificationError(f"Invalid manifest.tsv line: {ln!r}")
            key = (cols[2], cols[1])
            if key in tsv_rows:
                raise VerificationError(f"Duplicate manifest.tsv key: {key}")
            tsv_rows[key] = cols

        targets = profile["targets"]
        if len(targets) != len(tsv_rows):
            raise VerificationError(f"Target count mismatch: profile={len(targets)} vs manifest={len(tsv_rows)}")

        for t in targets:
            key = (t["layer"], t["name"])
            if key not in tsv_rows:
                raise VerificationError(f"Profile target missing from manifest.tsv: {key}")
            cols = tsv_rows[key]
            if cols[3] != t["official"]["md5"] or cols[4] != t["post"]["md5"] or cols[5] != t["post"]["file"]:
                raise VerificationError(f"Profile vs manifest.tsv hash mismatch on {key}")
            fp = full_dir / t["post"]["file"]
            if not fp.is_file():
                raise VerificationError(f"Missing built artifact file: {fp}")
            raw = fp.read_bytes()
            if len(raw) != t["post"]["size"]:
                raise VerificationError(f"Size mismatch on {fp}: {len(raw)} != {t['post']['size']}")
            if hashlib.md5(raw).hexdigest() != t["post"]["md5"]:
                raise VerificationError(f"MD5 mismatch on {fp}")
            if hashlib.sha256(raw).hexdigest() != t["post"]["sha256"]:
                raise VerificationError(f"SHA256 mismatch on {fp}")
            full_bytes += len(raw)
        full_targets = len(targets)

    return {
        "total_routes": (alias_count + delta_count + local_count) if db_path.is_file() else full_targets,
        "alias_count": alias_count,
        "delta_count": delta_count,
        "local_count": (delta_count + local_count) if db_path.is_file() else full_targets,
        "local_bytes": local_bytes if db_path.is_file() else full_bytes,
    }
