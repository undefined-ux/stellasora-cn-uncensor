"""Build a platform only when CN and INTL are both newer than its published patch."""
from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
import sys
from time import perf_counter

from stella_builder.cdn import CdnClient, PLATFORMS
from stella_builder.classifier import BuildPolicy
from stella_builder.manifest import parse_manifest
from stella_builder.patch_server import DEFAULT_PLATFORMS, build_site, patch_version, verify_platform
from stella_builder.pipeline import run_build_pipeline


def read_published_version(out_dir: Path, platform: str) -> int:
    """Return currently published $RES_VER for a platform, or 0 if not published yet."""
    manifest_path = out_dir / "patch" / platform / PLATFORMS[platform][1]
    if not manifest_path.is_file():
        return 0
    manifest = parse_manifest(manifest_path.read_bytes())
    return patch_version(manifest.res_ver)


def read_plan(path: Path) -> dict[str, tuple[int, int, int]]:
    plan = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        platform, cn, intl, *sizes = line.split()
        if sizes and (len(sizes) != 1 or not sizes[0].isdigit()):
            raise ValueError(f"Invalid download size in plan: {platform}")
        if platform not in PLATFORMS or platform in plan:
            raise ValueError(f"Invalid platform in plan: {platform}")
        plan[platform] = (patch_version(cn), patch_version(intl), int(sizes[0]) if sizes else 0)
    return plan


def sync_patches(
    out_dir: Path,
    cache_dir: Path,
    platforms: tuple[str, ...] = DEFAULT_PLATFORMS,
    workers: int = 4,
    dry_run: bool = False,
    summary_file: Path | None = None,
    plan_file: Path | None = None,
) -> list[dict]:
    """Finish all version checks before starting any asset downloads."""
    if summary_file is not None:
        summary_file.unlink(missing_ok=True)
    plan = read_plan(plan_file) if plan_file is not None else None
    cdn = CdnClient(cache_dir=cache_dir, merge_threads=max(1, workers))
    try:
        print(f"BSDIFF backend: {'Rust / Rayon' if cdn.merger else 'Python'} (workers={workers})")
        updated: list[dict] = []
        pending = {}

        for platform in platforms:
            if plan is not None and platform not in plan:
                continue
            published_ver = read_published_version(out_dir, platform)
            if plan is None:
                latest_ver = patch_version(cdn.fetch_res_version("cn", platform))
                intl_ver = patch_version(cdn.fetch_res_version("intl", platform))
            else:
                latest_ver, intl_ver, _ = plan[platform]
            print(f"[{platform}] published={published_ver}, cn={latest_ver}, intl={intl_ver}")

            if min(latest_ver, intl_ver) <= published_ver:
                print(f"[{platform}] Both regions must be newer, skipping.")
                continue

            pending[platform] = latest_ver

        print(f"Version checks complete: {len(pending)}/{len(platforms)} platforms need updates.")
        if dry_run:
            updated = [{"platform": p, "version": v, "dryRun": True} for p, v in pending.items()]
        elif pending:
            parallelism = min(len(pending), max(1, workers))
            base, extra = divmod(max(1, workers), parallelism)
            budgets = {p: base + int(i < extra) for i, p in enumerate(pending)}
            print(f"Parallel build workers: {budgets}")

            def build(platform: str, out_dir: Path, version: int) -> None:
                start = perf_counter()
                status = "failed"
                try:
                    run_build_pipeline(
                        platform=platform, out_dir=out_dir, version=version, cache_dir=cache_dir,
                        cdn=cdn, policy=BuildPolicy(), workers=budgets[platform],
                        log=lambda line: print(f"[{platform}] {line}"),
                    )
                    status = "ok"
                finally:
                    elapsed = perf_counter() - start
                    stats = cdn.stats.summary(platform, plan[platform][2] if plan else 0)
                    print(f"[{platform}][metrics] pipeline={status} build_s={elapsed:.2f} {stats}", flush=True)

            start_all = perf_counter()
            build_site(out_dir, tuple(pending), pending, build, parallelism=parallelism)
            for platform in pending:
                start_verify = perf_counter()
                verified = verify_platform(out_dir / "patch" / platform, platform)
                print(f"[{platform}][metrics] published_verify_s={perf_counter() - start_verify:.2f}")
                print(f"[{platform}] verified: {json.dumps(verified, ensure_ascii=False)}")
                updated.append(verified)
            print(f"[all][metrics] build_and_verify_wall_s={perf_counter() - start_all:.2f}")
    finally:
        if hasattr(cdn, "close"):
            cdn.close()

    if summary_file is not None and updated:
        parts = [f"{item['platform']}={item['version']}" for item in updated]
        summary_file.write_text(", ".join(parts) + "\n", encoding="utf-8")

    return updated


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check CN and INTL versions before building updated patches.",
    )
    parser.add_argument("--out-dir", type=Path, default=Path("."))
    parser.add_argument("--cache-dir", type=Path, default=Path(".cache/stella-builder"))
    parser.add_argument(
        "--platforms",
        nargs="+",
        choices=tuple(PLATFORMS),
        default=list(DEFAULT_PLATFORMS),
    )
    parser.add_argument("--workers", type=int, default=4, help="Total asset workers across selected platforms")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--summary-file", type=Path, default=None)
    parser.add_argument("--plan-file", type=Path, help="Use versions checked by check_versions.sh")
    args = parser.parse_args(argv)

    updated = sync_patches(
        out_dir=args.out_dir,
        cache_dir=args.cache_dir,
        platforms=tuple(args.platforms),
        workers=args.workers,
        dry_run=args.dry_run,
        summary_file=args.summary_file,
        plan_file=args.plan_file,
    )
    print(json.dumps({"updated": updated}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("stella_builder.cdn").setLevel(logging.INFO)
    sys.exit(main())
