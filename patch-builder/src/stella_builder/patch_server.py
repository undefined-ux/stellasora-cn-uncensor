"""Static PatchResServerUrl snapshots, with a separate manifest for each platform."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import re
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable, Iterator

from .cdn import PLATFORMS
from .manifest import parse_manifest
from .progress import progress
from .unity_fs import compute_unity_bundle_crc32
from .verifier import VerificationError, VerificationResult

DEFAULT_PLATFORMS = ("win", "and", "ios")


@dataclass(frozen=True)
class PatchBundle:
    name: str
    md5: str
    size: int
    crc: int
    tag: str
    strategy: str
    verification: VerificationResult


def patch_version(value: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]{0,18}", value) or int(value) >= 2**63:
        raise ValueError("Expected a positive Int64 patch version")
    return int(value)


def validate_name(name: str, seen: set[str]) -> None:
    if (not re.fullmatch(r"[^/\\:|\x00-\x1f#$]+\.unity3d", name)
            or name.casefold() in seen or name != name.strip()):
        raise VerificationError(f"Invalid or duplicate bundle name: {name!r}")
    seen.add(name.casefold())


def write_manifest(folder: Path, platform: str, version: int, client: str, bundles: list[PatchBundle]) -> None:
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,2}", client):
        raise VerificationError(f"Missing or invalid CN CLIENT_VER for {platform}")
    if not bundles:
        raise VerificationError(f"No changed bundles for {platform}; refusing to publish an empty patch")
    rows = [f"$RES_VER:{version}", f"$CLIENT_VER:{client}",
            "$CLIENT_VER_COMP_MODE:TARGET", "$CLEAR_EXPIRED_FILES:0"]
    for b in sorted(bundles, key=lambda item: item.name):
        if not b.verification.passed or re.search(r"[|\r\n]", b.tag):
            raise VerificationError(f"Invalid bundle or tag: {b.name}")
        rows.append(f"{b.name}|{b.md5}|{b.size}|{b.crc}|{b.tag}")
    (folder / PLATFORMS[platform][1]).write_bytes(("\n".join(rows) + "\n").encode("utf-8"))


def verify_platform(folder: Path, platform: str) -> dict:
    path = folder / PLATFORMS[platform][1]
    raw = path.read_bytes()
    manifest = parse_manifest(raw)
    version = patch_version(manifest.res_ver)
    lines = [s for s in raw.decode("utf-8").splitlines() if s and not s.startswith(("$", "#"))]
    if (not manifest.entries or len(lines) != len(manifest.entries)
            or any(line.count("|") != 4 for line in lines)
            or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,2}", manifest.client_ver)
            or manifest.headers.get("CLIENT_VER_COMP_MODE") != "TARGET"):
        raise VerificationError(f"Malformed or empty patch manifest: {path}")
    total = 0
    seen: set[str] = set()
    for i, (name, entry) in enumerate(manifest.entries.items(), 1):
        progress(f"[{platform}] Verifying size, MD5 and CRC {i}/{len(manifest.entries)} {name}")
        validate_name(name, seen)
        file = folder / name
        if file.is_symlink() or not file.is_file():
            raise VerificationError(f"Missing or linked bundle: {file}")
        data = file.read_bytes()
        if len(data) != entry.size or hashlib.md5(data).hexdigest() != entry.md5:
            raise VerificationError(f"Size or MD5 mismatch: {file}")
        if str(compute_unity_bundle_crc32(data)) != entry.crc:
            raise VerificationError(f"Unity CRC mismatch: {file}")
        total += len(data)
    return {"platform": platform, "version": version, "clientVersion": manifest.client_ver,
            "bundles": len(seen), "bytes": total, "manifest": f"patch/{platform}/{path.name}"}


@contextmanager
def _build_stage(out_dir: Path) -> Iterator[Path]:
    tmp = TemporaryDirectory(dir=out_dir, prefix=".build-")
    try:
        yield Path(tmp.name)
    finally:
        # Windows may still report a nonempty directory just after removing its
        # children. Retry cleanup only, never publication or rollback.
        for attempt in range(3):
            try:
                tmp.cleanup()
                break
            except OSError as exc:
                if getattr(exc, "winerror", None) != 145 or attempt == 2:
                    raise
                time.sleep(0.05)


def build_site(out_dir: Path, platforms: tuple[str, ...], version: int | dict[str, int],
               build: Callable, *, parallelism: int = 1) -> list[dict]:
    """Stage every requested platform before touching the current release."""
    versions = version if isinstance(version, dict) else dict.fromkeys(platforms, version)
    root = out_dir / "patch"
    for code in platforms:
        patch_version(str(versions[code]))
        previous = root / code / PLATFORMS[code][1]
        if previous.exists():
            current = parse_manifest(previous.read_bytes())
            if patch_version(current.res_ver) >= versions[code]:
                raise VerificationError(f"{code}: patch version must exceed {current.res_ver}")
    root.mkdir(parents=True, exist_ok=True)
    with _build_stage(out_dir) as stage:

        def stage_platform(code: str) -> dict:
            folder = stage / code
            folder.mkdir()
            try:
                build(platform=code, out_dir=folder, version=versions[code])
                return verify_platform(folder, code)
            finally:
                progress(None)

        if parallelism > 1:
            with ThreadPoolExecutor(max_workers=parallelism, thread_name_prefix="platform") as pool:
                results = list(pool.map(stage_platform, platforms))
        else:
            results = [stage_platform(code) for code in platforms]
        # Publish only manifests and files in the new snapshots. Leave unrelated files alone.
        config = "client_config.ini.example"
        (stage / config).write_text('{\n  "PatchResServerUrl": "http://127.0.0.1:5123/patch"\n}\n',
                                    encoding="utf-8", newline="\n")
        files = []
        manifests = []
        for code in platforms:
            folder = stage / code
            dest = root / code
            manifest = folder / PLATFORMS[code][1]
            manifests.append((manifest, dest / manifest.name))
            files.extend((p, dest / p.relative_to(folder)) for p in folder.rglob("*")
                         if p.is_file() and p != manifest)
        progress(f"Publishing {len(files)} bundles for {platforms}")
        _publish(files + [(stage / config, out_dir / config)] + manifests, stage)
    return results


def _publish(files: list[tuple[Path, Path]], stage: Path) -> None:
    """Roll back replaced files if publication fails, e.g. because Windows locks a file."""
    moved = []
    try:
        for index, (source, target) in enumerate(files):
            target.parent.mkdir(parents=True, exist_ok=True)
            backup = stage / f"old-{index}"
            if target.exists():
                if not target.is_file() or target.is_symlink():
                    raise VerificationError(f"Invalid output file: {target}")
                target.replace(backup)
            moved.append((source, target, backup))
            source.replace(target)
    except BaseException:
        for source, target, backup in reversed(moved):
            if not source.exists():
                target.replace(source)
            if backup.exists():
                backup.replace(target)
        raise
