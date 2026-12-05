"""Command-line interface for Stella Sora uncensor build layer."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .cdn import CdnClient
from .classifier import BuildPolicy
from .db import lookup_route_by_path, read_routes_db
from .discover import run_discover
from .pipeline import run_build_pipeline, scan_candidates, verify_output_dir
from .release_tools import evaluate_update, package_release_artifacts, write_github_outputs
from .worker_bundle import export_worker_bundle


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="stella-builder",
        description="Stella Sora uncensor build layer (CDN index -> patch chain -> alias/overlay DB -> verification).",
    )
    sub = p.add_subparsers(dest="command", required=True)

    # scan
    ps = sub.add_parser("scan", help="Fetch CDN indices & patch manifests and list art diff candidates.")
    ps.add_argument("--platform", choices=["win", "and", "ios"], default="win")
    ps.add_argument("--cache-dir", type=Path, default=Path(".cache/stella-builder"))
    ps.add_argument("--policy", type=Path, default=None)
    ps.add_argument("--only", nargs="*", default=None, help="Glob patterns to filter candidate bundle names.")
    ps.add_argument("--out-json", type=Path, default=None, help="Optional JSON path to save scan results.")

    # build
    pb = sub.add_parser("build", help="Run full build pipeline from CDN file lists to verified routes.db + overlays.")
    pb.add_argument("--platform", choices=["win", "and", "ios"], default="win")
    pb.add_argument(
        "--mode",
        choices=["proxy", "proxy-delta", "full-pack"],
        default="proxy-delta",
        help="'proxy-delta' (default, ultra-compact): record Foreign CDN aliases + tiny SSPATCH1 deltas. 'proxy': full overlays. 'full-pack': offline xtlr-uncensor layout.",
    )
    pb.add_argument("--out-dir", type=Path, required=True, help="Output directory for routes.db / proxy-routes.json / overlays/.")
    pb.add_argument("--cache-dir", type=Path, default=Path(".cache/stella-builder"))
    pb.add_argument("--policy", type=Path, default=None, help="Optional JSON build policy override file.")
    pb.add_argument("--only", nargs="*", default=None, help="Glob patterns to build only matching bundle names.")
    pb.add_argument("--workers", type=int, default=4, help="Parallel worker count for download/synthesis.")
    pb.add_argument("--export-previews", action="store_true", help="Export CN vs Foreign PNG previews for patched textures.")
    pb.add_argument(
        "--negative-test",
        choices=["none", "first", "all"],
        default="first",
        help="Run 1-bit out-of-bounds tamper negative self-test on patched bundles.",
    )

    # verify
    pv = sub.add_parser("verify", help="Verify an existing build output directory (routes.db, overlays, CRC32, hashes).")
    pv.add_argument("out_dir", type=Path)

    # lookup
    pl = sub.add_parser("lookup", help="Query routes.db by request path (or list all routes if --path is omitted).")
    pl.add_argument("db_path", type=Path)
    pl.add_argument("--path", default=None, help="Request path to lookup, e.g. /res/win/char_2d_10801.unity3d")

    # discover
    pd = sub.add_parser(
        "discover",
        help="Run deterministic 4-stage discovery funnel on unknown (non-9-family) diff bundles.",
    )
    pd.add_argument("--platform", choices=["win", "and", "ios"], default="and")
    pd.add_argument("--out-dir", type=Path, required=True, help="Output directory for discover-report.{json,md} and triage/ PNGs.")
    pd.add_argument("--cache-dir", type=Path, default=Path(".cache/stella-builder"))
    pd.add_argument("--include-known", action="store_true", help="Also probe the 9 already-known art families.")
    pd.add_argument("--art-only", action="store_true", help="Probe all 9 art families + ui_big_sprites.unity3d (skip non-art bundles).")
    pd.add_argument("--only", nargs="*", default=None, help="Optional glob patterns to restrict probed bundle names.")
    pd.add_argument("--workers", type=int, default=4, help="Parallel worker count.")
    pd.add_argument("--no-previews", action="store_true", help="Skip generating 3-panel Diff Heatmap PNGs.")

    # check-update
    pc = sub.add_parser(
        "check-update",
        help="Check CN/INTL CDN manifests against previous release-meta.json to decide if a rebuild is needed.",
    )
    pc.add_argument("--platform", choices=["win", "and", "ios"], default="and")
    pc.add_argument("--cache-dir", type=Path, default=Path(".cache/stella-builder"))
    pc.add_argument("--policy", type=Path, default=None)
    pc.add_argument("--prev-meta", type=Path, default=None, help="Path to previous release-meta.json (if any).")
    pc.add_argument(
        "--prev-worker-manifest",
        type=Path,
        default=None,
        help="Path to current live GitHub worker-manifest-v2.json to check format/version sync.",
    )
    pc.add_argument(
        "--require-worker-schema",
        action="store_true",
        help="Require live GitHub worker-manifest-v2.json to match current immutable sharded schema & CDN version.",
    )
    pc.add_argument(
        "--prev-r2-worker-manifest",
        type=Path,
        default=None,
        help="Path to current live R2 worker-manifest-v2.json to check format/version sync.",
    )
    pc.add_argument(
        "--require-r2-worker-schema",
        action="store_true",
        help="Require live R2 worker-manifest-v2.json to match current immutable sharded schema & CDN version.",
    )
    pc.add_argument("--force", action="store_true", help="Force needs_update=true regardless of previous release.")
    pc.add_argument("--out-json", type=Path, default=None, help="Optional JSON path to save update-check result.")
    pc.add_argument("--github-output", type=Path, default=None, help="Optional $GITHUB_OUTPUT file to append outputs.")

    # package-release
    pr = sub.add_parser(
        "package-release",
        help="Package verified diff (proxy-delta) and full (full-pack) builds into GitHub Release assets.",
    )
    pr.add_argument("--diff-dir", type=Path, required=True, help="Output directory from `--mode proxy-delta`.")
    pr.add_argument("--full-dir", type=Path, required=True, help="Output directory from `--mode full-pack`.")
    pr.add_argument("--out-dir", type=Path, required=True, help="Destination directory for release assets.")
    pr.add_argument("--tag", default=None, help="Override release tag name.")
    pr.add_argument("--candidates-sha256", default=None, help="Candidate fingerprint from check-update.")
    pr.add_argument("--discover-dir", type=Path, default=None, help="Optional discover output directory to attach.")
    pr.add_argument("--skip-verify", action="store_true", help="Skip re-running verify_output_dir before packaging.")

    # export-worker
    pw = sub.add_parser(
        "export-worker",
        help="Export a pre-rendered R2 bundle (full .unity3d + rewritten /meta & manifests) for zero-CPU CF Worker.",
    )
    pw.add_argument("--full-dir", type=Path, required=True, help="Verified output directory from `--mode full-pack`.")
    pw.add_argument("--out-dir", type=Path, required=True, help="Output root directory for R2 sync (`<out>/<plat>/...`).")
    pw.add_argument("--cache-dir", type=Path, default=Path(".cache/stella-builder"))

    return p


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "scan":
        policy = BuildPolicy.from_json(args.policy) if args.policy else BuildPolicy()
        cdn = CdnClient(cache_dir=args.cache_dir)
        res = scan_candidates(cdn, args.platform, policy, only_patterns=args.only)
        by_fam: dict[str, int] = {}
        by_layer: dict[str, int] = {}
        for c in res.candidates:
            by_fam[c.family] = by_fam.get(c.family, 0) + 1
            by_layer[c.layer] = by_layer.get(c.layer, 0) + 1
        print("\nCandidate summary:")
        print("  by layer :", by_layer)
        print("  by family:", dict(sorted(by_fam.items())))
        if args.out_json:
            args.out_json.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "platform": res.platform,
                "cn_latest_res_ver": res.cn_snapshot.latest_manifest.res_ver,
                "cn_game_ver": res.cn_snapshot.latest_manifest.game_ver,
                "intl_latest_res_ver": res.foreign_snapshot.latest_manifest.res_ver,
                "candidates": [
                    {
                        "name": c.name,
                        "family": c.family,
                        "layer": c.layer,
                        "cn_md5": c.cn_state.latest_entry.md5,
                        "cn_size": c.cn_state.latest_entry.size,
                        "cn_patch_steps": [s.patch_filename for s in c.cn_state.patch_steps],
                        "intl_md5": c.foreign_state.latest_entry.md5,
                        "intl_size": c.foreign_state.latest_entry.size,
                        "intl_patch_steps": [s.patch_filename for s in c.foreign_state.patch_steps],
                    }
                    for c in res.candidates
                ],
                "non_art_diffs": res.non_art_diffs,
                "cn_only_art": res.cn_only_art,
            }
            args.out_json.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            print(f"  saved    : {args.out_json}")
        return 0

    if args.command == "build":
        policy = BuildPolicy.from_json(args.policy) if args.policy else BuildPolicy()
        run_build_pipeline(
            platform=args.platform,
            out_dir=args.out_dir,
            cache_dir=args.cache_dir,
            mode=args.mode,
            policy=policy,
            only_patterns=args.only,
            workers=args.workers,
            export_previews=args.export_previews,
            negative_test_mode=args.negative_test,
        )
        return 0

    if args.command == "verify":
        stats = verify_output_dir(args.out_dir)
        print(
            f"OK: verified {stats['total_routes']} routes "
            f"(alias={stats['alias_count']}, local={stats['local_count']}, local_bytes={stats['local_bytes']:,}) "
            f"in {args.out_dir}"
        )
        return 0

    if args.command == "lookup":
        if args.path:
            row = lookup_route_by_path(args.db_path, args.path)
            if row is None:
                print(f"NOT FOUND: {args.path}")
                return 1
            print(json.dumps(row, indent=2, ensure_ascii=False))
            return 0
        meta, rows = read_routes_db(args.db_path)
        print("META:", json.dumps(meta, ensure_ascii=False))
        for r in rows:
            print(f"{r['action']:5s} {r['layer']:2s} {r['request_path']} -> {r['proxy_target']}")
        return 0

    if args.command == "discover":
        run_discover(
            platform=args.platform,
            out_dir=args.out_dir,
            cache_dir=args.cache_dir,
            include_known=args.include_known,
            art_only=args.art_only,
            only_patterns=args.only,
            workers=args.workers,
            export_previews=not args.no_previews,
        )
        return 0

    if args.command == "check-update":
        policy = BuildPolicy.from_json(args.policy) if args.policy else BuildPolicy()
        cdn = CdnClient(cache_dir=args.cache_dir)
        scan = scan_candidates(cdn, args.platform, policy)
        prev_meta = None
        if args.prev_meta and args.prev_meta.is_file():
            prev_meta = json.loads(args.prev_meta.read_text(encoding="utf-8"))
        prev_worker_manifest = None
        if args.prev_worker_manifest and args.prev_worker_manifest.is_file():
            try:
                prev_worker_manifest = json.loads(args.prev_worker_manifest.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                prev_worker_manifest = None
        prev_r2_worker_manifest = None
        if args.prev_r2_worker_manifest and args.prev_r2_worker_manifest.is_file():
            try:
                prev_r2_worker_manifest = json.loads(args.prev_r2_worker_manifest.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                prev_r2_worker_manifest = None
        result = evaluate_update(
            scan,
            prev_meta=prev_meta,
            force=args.force,
            prev_worker_manifest=prev_worker_manifest,
            require_worker_schema=args.require_worker_schema,
            prev_r2_worker_manifest=prev_r2_worker_manifest,
            require_r2_worker_schema=args.require_r2_worker_schema,
        )
        if args.out_json:
            args.out_json.parent.mkdir(parents=True, exist_ok=True)
            args.out_json.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if args.github_output:
            write_github_outputs(result, args.github_output)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0

    if args.command == "package-release":
        result = package_release_artifacts(
            diff_dir=args.diff_dir,
            full_dir=args.full_dir,
            out_dir=args.out_dir,
            tag=args.tag,
            candidates_sha256=args.candidates_sha256,
            discover_dir=args.discover_dir,
            verify=not args.skip_verify,
        )
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0

    if args.command == "export-worker":
        result = export_worker_bundle(
            full_dir=args.full_dir,
            out_dir=args.out_dir,
            cache_dir=args.cache_dir,
        )
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
