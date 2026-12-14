"""Command-line interface for Stella Sora uncensor build layer."""
from __future__ import annotations

import argparse
import json
import sys
from functools import partial
from pathlib import Path

from .cdn import CdnClient, PLATFORMS
from .classifier import BuildPolicy
from .discover import run_discover
from .pipeline import run_build_pipeline, scan_candidates
from .patch_server import DEFAULT_PLATFORMS, build_site, patch_version, verify_platform


def _platform(code: str) -> str:
    return "and" if code.lower() == "android" else code.lower()


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="stella-builder",
        description="Build and verify standalone PatchResServerUrl snapshots.",
    )
    sub = p.add_subparsers(dest="command", required=True)

    # scan
    ps = sub.add_parser("scan", help="Fetch CDN indices & patch manifests and list art diff candidates.")
    ps.add_argument("--platform", type=_platform, choices=tuple(PLATFORMS), default="win")
    ps.add_argument("--cache-dir", type=Path, default=Path(".cache/stella-builder"))
    ps.add_argument("--policy", type=Path, default=None)
    ps.add_argument("--only", nargs="*", default=None, help="Glob patterns to filter candidate bundle names.")
    ps.add_argument("--out-json", type=Path, default=None, help="Optional JSON path to save scan results.")

    # build
    pb = sub.add_parser("build", help="Build patch-server snapshots for Windows, Android and iOS by default.")
    pb.add_argument("--platform", type=_platform, choices=tuple(PLATFORMS),
                    help="Limit to one platform (android is an alias for and).")
    pb.add_argument("--mode", choices=["patch-server"], default="patch-server")
    pb.add_argument("--out-dir", type=Path, default=Path("out/site"))
    pb.add_argument("--patch-version", type=patch_version, required=True, help="Increasing positive integer.")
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
    pv = sub.add_parser("verify", help="Verify static patch manifests and bundles.")
    pv.add_argument("out_dir", type=Path, nargs="?", default=Path("out/site"))
    pv.add_argument("--platform", type=_platform, choices=tuple(PLATFORMS))

    # discover
    pd = sub.add_parser(
        "discover",
        help="Run deterministic 4-stage discovery funnel on unknown (non-9-family) diff bundles.",
    )
    pd.add_argument("--platform", type=_platform, choices=tuple(PLATFORMS), default="and")
    pd.add_argument("--out-dir", type=Path, required=True, help="Output directory for discover-report.{json,md} and triage/ PNGs.")
    pd.add_argument("--cache-dir", type=Path, default=Path(".cache/stella-builder"))
    pd.add_argument("--include-known", action="store_true", help="Also probe the 9 already-known art families.")
    pd.add_argument("--art-only", action="store_true", help="Probe all 9 art families + ui_big_sprites.unity3d (skip non-art bundles).")
    pd.add_argument("--only", nargs="*", default=None, help="Optional glob patterns to restrict probed bundle names.")
    pd.add_argument("--workers", type=int, default=4, help="Parallel worker count.")
    pd.add_argument("--no-previews", action="store_true", help="Skip generating 3-panel Diff Heatmap PNGs.")

    return p


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "scan":
        policy = BuildPolicy.from_json(args.policy) if args.policy else BuildPolicy()
        with CdnClient(cache_dir=args.cache_dir) as cdn:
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
        if args.workers < 1:
            parser.error("--workers must be positive")
        platforms = (args.platform,) if args.platform else DEFAULT_PLATFORMS
        build = partial(
            run_build_pipeline,
            cache_dir=args.cache_dir,
            policy=BuildPolicy.from_json(args.policy) if args.policy else BuildPolicy(),
            only_patterns=args.only,
            workers=args.workers,
            export_previews=args.export_previews,
            negative_test_mode=args.negative_test,
        )
        results = build_site(args.out_dir, platforms, args.patch_version, build)
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0

    if args.command == "verify":
        root = args.out_dir / "patch"
        platforms = [args.platform] if args.platform else [
            code for code in PLATFORMS if (root / code).is_dir()
        ]
        if not platforms:
            parser.error(f"No patch platform directories under {root}")
        print(json.dumps([verify_platform(root / code, code) for code in platforms], indent=2))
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

    return 1


if __name__ == "__main__":
    sys.exit(main())
