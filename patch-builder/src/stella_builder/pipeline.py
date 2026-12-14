"""Build complete, verified PatchResServerUrl bundles for one platform."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import fnmatch
import hashlib
from pathlib import Path
from time import perf_counter
from typing import Callable

from .cdn import PLATFORMS, CdnClient, RegionSnapshot
from .classifier import BuildPolicy, BundlePlan, analyze_bundle_pair, classify_bundle_family
from .manifest import ResolvedAssetState
from .progress import progress
from .patch_server import PatchBundle, validate_name, write_manifest
from .unity_fs import (
    BundlePPtrSummary,
    bundle_read_scope,
    compute_unity_bundle_crc32,
    export_texture_png,
    inspect_bundle_dependencies,
    inspect_bundle_pptrs,
    inspect_platform_manifest_rdeps,
    inspect_textures,
    patch_bundle_textures,
    rewrite_l2d_noncen_to_cen,
)
from .verifier import verify_built_bundle, verify_cross_bundle_references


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

    progress(f"[{platform}] Comparing {len(cn_snap.assets)} CN assets against INTL")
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


@bundle_read_scope()
def _process_one_candidate(
    cdn: CdnClient,
    cn_snap: RegionSnapshot,
    foreign_snap: RegionSnapshot,
    cand: CandidateAsset,
    policy: BuildPolicy,
    out_dir: Path,
    preview_dir: Path | None,
    run_negative_test: bool,
    foreign_based_bundles: set[str] | None = None,
    inputs: tuple[bytes, bytes] | None = None,
) -> tuple[PatchBundle | None, BundlePlan, BundlePPtrSummary | None]:
    if inputs is None:
        progress(f"[{cn_snap.platform}] Fetching CN {cand.name}")
        cn_bytes = cdn.fetch_latest_asset(cn_snap, cand.name)
        progress(f"[{cn_snap.platform}] Fetching INTL {cand.name}")
        foreign_bytes = cdn.fetch_latest_asset(foreign_snap, cand.name)
    else:
        cn_bytes, foreign_bytes = inputs
    progress(f"[{cn_snap.platform}] Analyzing {cand.name}")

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
        foreign_base_dependencies=matched_foreign_deps or None,
    )

    if plan.strategy == "skip":
        return None, plan, None

    progress(f"[{cn_snap.platform}] {plan.strategy} {cand.name}")
    if plan.strategy == "patch_textures":
        foreign_textures, _ = inspect_textures(foreign_bytes)
        by_name = {t.name: foreign_raw_by_pid[t.path_id] for t in foreign_textures}
        replacements = [(sl, by_name[sl.foreign_texture_name]) for sl in plan.authorized_slices]
        built_bytes = patch_bundle_textures(cn_bytes, replacements)
    elif plan.strategy == "rewrite_l2d_cen":
        built_bytes = rewrite_l2d_noncen_to_cen(foreign_bytes)
    elif plan.strategy == "reuse_foreign":
        built_bytes = foreign_bytes
    else:
        raise ValueError(f"Unknown build strategy: {plan.strategy!r}")

    if preview_dir is not None and plan.authorized_slices:
        bundle_prev = preview_dir / cand.name
        for sl in plan.authorized_slices:
            export_texture_png(cn_bytes, sl.texture_name, bundle_prev / f"{sl.texture_name}.cn.png")
            export_texture_png(foreign_bytes, sl.foreign_texture_name, bundle_prev / f"{sl.texture_name}.foreign.png")

    progress(f"[{cn_snap.platform}] Verifying built bundle {cand.name}")
    verification = verify_built_bundle(
        plan=plan,
        cn_bytes=cn_bytes,
        foreign_bytes=foreign_bytes,
        built_bytes=built_bytes,
        run_negative_test=run_negative_test,
    )
    pptr_summary = inspect_bundle_pptrs(cand.name, built_bytes)

    if built_bytes == cn_bytes:
        return None, plan, None
    record = PatchBundle(
        name=cand.name,
        md5=hashlib.md5(built_bytes).hexdigest(),
        size=len(built_bytes),
        crc=compute_unity_bundle_crc32(built_bytes),
        tag=cand.cn_state.latest_entry.extra,
        strategy=plan.strategy,
        verification=verification,
    )
    (out_dir / cand.name).write_bytes(built_bytes)
    return record, plan, pptr_summary


def _asset_batches(candidates: list[CandidateAsset]):
    """Keep each CN/INTL pair together, even if a single pair exceeds the target."""
    batch = []
    size = 0
    for cand in candidates:
        pair_size = cand.cn_state.latest_entry.size + cand.foreign_state.latest_entry.size
        if batch and (len(batch) >= 8 or size + pair_size > 96 * 1024 * 1024):
            yield batch
            batch, size = [], 0
        batch.append(cand)
        size += pair_size
    if batch:
        yield batch


def run_build_pipeline(
    platform: str,
    out_dir: Path,
    cache_dir: Path,
    version: int,
    policy: BuildPolicy | None = None,
    only_patterns: list[str] | None = None,
    workers: int = 4,
    export_previews: bool = False,
    negative_test_mode: str = "first",  # 'none' | 'first' | 'all'
    log: Callable[[str], None] = print,
    cdn: CdnClient | None = None,
) -> None:
    """Write one platform into a private staging directory."""
    policy = policy or BuildPolicy()
    cdn = cdn or CdnClient(cache_dir=cache_dir, merge_threads=max(1, workers))
    started = perf_counter()
    scan = scan_candidates(cdn, platform, policy, only_patterns=only_patterns, log=log)
    scanned = perf_counter()

    seen = set()
    for candidate in scan.candidates:
        validate_name(candidate.name, seen)
    out_dir.mkdir(parents=True, exist_ok=True)
    preview_dir = (out_dir / "previews") if export_previews else None

    built_targets: list[PatchBundle] = []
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

    log(f"[3/4] Processing {total_cands} candidates (workers={workers}, phase1_l2d={len(phase1)}, phase2_rest={len(phase2)})...")

    done = 0
    progress(f"[{platform}] Processing bundles: {done}/{total_cands} completed")

    def _record_result(cand: CandidateAsset, rec: PatchBundle | None, plan: BundlePlan, pptr: BundlePPtrSummary | None) -> None:
        nonlocal done, neg_tested_once
        done += 1
        progress(f"[{platform}] Processing bundles: {done}/{total_cands} completed")
        if rec is not None:
            built_targets.append(rec)
            if pptr is not None:
                target_pptrs[rec.name] = pptr
            if rec.strategy in ("rewrite_l2d_cen", "reuse_foreign"):
                foreign_based_bundles.add(rec.name)
            if rec.verification.negative_test_passed and rec.strategy == "patch_textures":
                neg_tested_once = True
            log(
                f"      [{done}/{total_cands}] PATCH {cand.layer:2s} {cand.name:<38s} "
                f"({rec.strategy}, {rec.verification.summary})"
            )
        else:
            log(f"      [{done}/{total_cands}] SKIP   {cand.layer:2s} {cand.name:<38s} ({plan.reason})")

    def _run_phase(cands: list[CandidateAsset], known_foreign_deps: set[str] | None) -> None:
        if not cands:
            return

        def process(cand: CandidateAsset, inputs: tuple[bytes, bytes] | None):
            try:
                do_neg = negative_test_mode == "all" or (
                    negative_test_mode == "first" and (
                        (not neg_tested_once and cand.family in ("icon", "ui_gachacover_cover"))
                        if workers <= 1 else cand.name == first_neg_name
                    )
                )
                return _process_one_candidate(
                    cdn, scan.cn_snapshot, scan.foreign_snapshot, cand, policy, out_dir,
                    preview_dir, do_neg, known_foreign_deps, inputs,
                )
            finally:
                progress(None)

        def process_batch(pool, batch, blobs):
            pairs = [(blobs[i], blobs[i + 1]) for i in range(0, len(blobs), 2)] if blobs else [None] * len(batch)
            if workers <= 1:
                for cand, pair in zip(batch, pairs, strict=True):
                    _record_result(cand, *process(cand, pair))
                return
            futures = {pool.submit(process, cand, pair): cand for cand, pair in zip(batch, pairs, strict=True)}
            for fut in as_completed(futures):
                cand = futures[fut]
                try:
                    _record_result(cand, *fut.result())
                except Exception as exc:
                    log(f"ERROR {platform}/{cand.name}: {exc!r}")
                    raise

        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            if not getattr(cdn, "merger", None):
                process_batch(pool, cands, None)
                return

            # At most one batch of merged bytes can wait behind the active Unity work.
            batches = iter(_asset_batches(cands))
            with ThreadPoolExecutor(max_workers=max(1, workers)) as downloads, ThreadPoolExecutor(1) as prefetch:
                def fetch(batch):
                    try:
                        requests = [(snap, cand.name) for cand in batch
                                    for snap in (scan.cn_snapshot, scan.foreign_snapshot)]
                        progress(f"[{platform}] Preparing {len(requests)} files from {batch[0].name}")
                        return cdn.fetch_assets(requests, downloads)
                    finally:
                        progress(None)

                batch = next(batches)
                future = prefetch.submit(fetch, batch)
                while batch:
                    blobs = future.result()
                    following = next(batches, None)
                    if following:
                        future = prefetch.submit(fetch, following)
                    process_batch(pool, batch, blobs)
                    del blobs
                    batch = following

    _run_phase(phase1, None)
    l2d_done = perf_counter()
    _run_phase(phase2, set(foreign_based_bundles))
    processed = perf_counter()

    # Cross-bundle PPtr integrity gate: verify EVERY cross-bundle PPtr targeting any built bundle
    # (including unmodified CN bundles that depend on a Foreign-based built bundle in `{plat}.unity3d`).
    extra_dep_pptrs: dict[str, BundlePPtrSummary] = {}
    plat_code = PLATFORMS[platform][0]
    manifest_bundle_name = f"{plat_code}.unity3d"
    if not only_patterns and manifest_bundle_name in scan.cn_snapshot.assets and foreign_based_bundles:
        progress(f"[{platform}] Reading dependencies from {manifest_bundle_name}")
        manifest_bundle_bytes = cdn.fetch_latest_asset(scan.cn_snapshot, manifest_bundle_name)
        rdeps_map = inspect_platform_manifest_rdeps(manifest_bundle_bytes)
        built_names = set(target_pptrs.keys())
        unbuilt_dependents: set[str] = set()
        for f_name in foreign_based_bundles:
            for dep_fn in rdeps_map.get(f_name, ()):
                if dep_fn not in built_names and dep_fn in scan.cn_snapshot.assets:
                    unbuilt_dependents.add(dep_fn)
        for i, dep_fn in enumerate(sorted(unbuilt_dependents), 1):
            progress(f"[{platform}] Checking dependency {i}/{len(unbuilt_dependents)} {dep_fn}")
            dep_bytes = cdn.fetch_latest_asset(scan.cn_snapshot, dep_fn)
            dep_pptr = inspect_bundle_pptrs(dep_fn, dep_bytes)
            if dep_pptr is not None:
                extra_dep_pptrs[dep_fn] = dep_pptr

    progress(f"[{platform}] Checking cross-bundle references")
    edges_checked, pptrs_checked = verify_cross_bundle_references(target_pptrs, extra_dep_pptrs)
    log(f"      Cross-bundle PPtr gate passed: {edges_checked} edge(s), {pptrs_checked:,} PPtr(s) verified (0 dangling).")

    log(f"[4/4] Writing {len(built_targets)} complete bundles for {platform} (patch {version})")
    client = scan.cn_snapshot.latest_manifest.client_ver or scan.cn_snapshot.base_manifest.client_ver
    progress(f"[{platform}] Writing manifest for {len(built_targets)} bundles")
    write_manifest(out_dir, platform, version, client, built_targets)
    log(f"[metrics] scan_s={scanned - started:.2f} l2d_s={l2d_done - scanned:.2f} "
        f"other_bundles_s={processed - l2d_done:.2f} dependencies_and_manifest_s={perf_counter() - processed:.2f}")
