"""Pre-rendered static R2 bundle exporter for zero-CPU Cloudflare Worker routing."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
from typing import Any

from .cdn import PLATFORMS, REGIONS, CdnClient, IndexedFile, RegionSnapshot, decode_cdn_index, encode_cdn_index
from .verifier import VerificationError

PATCH_ASSET_RE = re.compile(r"^p_(\d+)_([undUND])\.(.+)$")
PATCH_NEW_ASSET_RE = re.compile(r"^p_(\d+)_[nN]\.(.+)$")


def _md5_bytes(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _rewrite_asset_line(line: str, routes: dict[str, dict[str, Any]]) -> str:
    stripped = line.rstrip("\r")
    if not stripped or stripped.startswith("$"):
        return line
    sep = stripped.find("|")
    if sep <= 0:
        return line
    name = stripped[:sep]
    route = routes.get(name)
    if route is None:
        return line
    fields = stripped.split("|")
    if len(fields) < 5:
        return line
    target = route["target"]
    fields[1] = str(target["md5"]).lower()
    fields[2] = str(target["size"])
    fields[3] = str(target["crc"])
    rebuilt = "|".join(fields)
    return f"{rebuilt}\r" if line.endswith("\r") else rebuilt


def _rewrite_patch_manifest(original: str, routes: dict[str, dict[str, Any]]) -> tuple[str, int, int]:
    out: list[str] = []
    patch_count = 0
    total_patch_bytes = 0

    for line in original.split("\n"):
        stripped = line.rstrip("\r")
        if stripped.startswith("$BIN_DIFF_PATCH_FILE:"):
            spec = stripped[len("$BIN_DIFF_PATCH_FILE:") :]
            parts = spec.split("|")
            patch_name = parts[0] if parts else ""
            m = PATCH_ASSET_RE.match(patch_name)
            op_char = m.group(2).lower() if m else ""
            target_name = m.group(3) if m else ""
            route = routes.get(target_name) if target_name else None

            if route is not None:
                if op_char == "u":
                    # Strip CN binary-diff directive; client uses pre-built full bundle directly
                    continue
                if op_char == "n":
                    target = route["target"]
                    if len(parts) >= 3:
                        parts[1] = str(target["md5"]).lower()
                        parts[2] = str(target["size"])
                    rebuilt = "$BIN_DIFF_PATCH_FILE:" + "|".join(parts)
                    out.append(f"{rebuilt}\r" if line.endswith("\r") else rebuilt)
                    patch_count += 1
                    total_patch_bytes += int(target["size"])
                    continue

            out.append(line)
            patch_count += 1
            if len(parts) >= 3 and parts[2].isdigit():
                total_patch_bytes += int(parts[2])
            continue

        out.append(_rewrite_asset_line(line, routes))

    return "\n".join(out), patch_count, total_patch_bytes


def _rewrite_main_manifest(
    original: str,
    routes: dict[str, dict[str, Any]],
    patch_stats: dict[int, tuple[int, int]],
) -> str:
    out: list[str] = []
    for line in original.split("\n"):
        stripped = line.rstrip("\r")
        if stripped.startswith("$BIN_DIFF_PATCH_INFO:"):
            spec = stripped[len("$BIN_DIFF_PATCH_INFO:") :]
            parts = spec.split("|")
            k = int(parts[0]) if parts and parts[0].isdigit() else None
            stats = patch_stats.get(k) if k is not None else None
            if len(parts) >= 4 and stats is not None:
                parts[2] = str(stats[0])
                parts[3] = str(stats[1])
                rebuilt = "$BIN_DIFF_PATCH_INFO:" + "|".join(parts)
                out.append(f"{rebuilt}\r" if line.endswith("\r") else rebuilt)
                continue
            out.append(line)
            continue

        out.append(_rewrite_asset_line(line, routes))
    return "\n".join(out)


def _link_or_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def export_worker_bundle(
    full_dir: Path,
    out_dir: Path,
    cache_dir: Path | None = None,
    cn_snapshot: RegionSnapshot | None = None,
) -> dict[str, Any]:
    """
    Export a fully pre-rendered, zero-CPU R2 site directory from a verified `full-pack` build:
      <out_dir>/<plat>/
        ├── meta/<plat>.html             (pre-rewritten & AES-128-CBC encrypted CN index)
        ├── manifests/ss_<plat>.mani     (pre-rewritten main manifest + _add + p_k_m.*)
        ├── data/full/*.unity3d          (all full uncensored bundles, zero diff!)
        └── worker-manifest.json         (tiny lookup map for Cloudflare Worker)
    """
    routes_path = full_dir / "proxy-routes.json"
    report_path = full_dir / "build-report.json"
    if not routes_path.is_file() or not report_path.is_file():
        raise VerificationError(f"Expected proxy-routes.json and build-report.json in {full_dir}")

    proxy_routes = json.loads(routes_path.read_text(encoding="utf-8"))
    report = json.loads(report_path.read_text(encoding="utf-8"))
    platform = str(proxy_routes["platform"])
    if platform not in PLATFORMS:
        raise ValueError(f"Unsupported platform in proxy-routes.json: {platform!r}")

    routes: dict[str, dict[str, Any]] = proxy_routes.get("routes", {})
    for name, route in routes.items():
        if route.get("action") != "local":
            raise VerificationError(
                f"export-worker requires a full-pack build (all routes action='local'), got {route.get('action')!r} for {name}"
            )

    if cn_snapshot is None:
        if cache_dir is None:
            raise ValueError("Either cn_snapshot or cache_dir must be provided")
        cn_snapshot = CdnClient(cache_dir=cache_dir).fetch_snapshot("cn", platform)

    if cn_snapshot.platform != platform:
        raise ValueError(f"Snapshot platform {cn_snapshot.platform!r} != build platform {platform!r}")

    _, main_mani_name, add_mani_name = PLATFORMS[platform]
    if main_mani_name not in cn_snapshot.raw_manifests:
        raise VerificationError(f"CN snapshot missing raw manifest {main_mani_name}")

    plat_dir = out_dir / platform
    meta_dir = plat_dir / "meta"
    mani_dir = plat_dir / "manifests"
    full_out_dir = plat_dir / "data" / "full"
    meta_dir.mkdir(parents=True, exist_ok=True)
    mani_dir.mkdir(parents=True, exist_ok=True)
    full_out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Pre-rewrite patch manifests first so `$BIN_DIFF_PATCH_INFO` in main manifest is exact
    patch_ver = cn_snapshot.base_manifest.bin_diff_patch_ver
    patch_stats: dict[int, tuple[int, int]] = {}
    rendered_manifests: dict[str, bytes] = {}

    for k in range(1, patch_ver + 1):
        p_name = f"p_{k}_m.{main_mani_name}"
        raw = cn_snapshot.raw_manifests.get(p_name)
        if raw is None:
            continue
        text, p_count, p_bytes = _rewrite_patch_manifest(raw.decode("utf-8"), routes)
        patch_stats[k] = (p_count, p_bytes)
        rendered_manifests[p_name] = text.encode("utf-8")

    # 2. Pre-rewrite main manifest & optional add manifest
    main_text = _rewrite_main_manifest(
        cn_snapshot.raw_manifests[main_mani_name].decode("utf-8"),
        routes,
        patch_stats,
    )
    rendered_manifests[main_mani_name] = main_text.encode("utf-8")

    if add_mani_name in cn_snapshot.raw_manifests:
        add_text = "\n".join(
            _rewrite_asset_line(ln, routes)
            for ln in cn_snapshot.raw_manifests[add_mani_name].decode("utf-8").split("\n")
        )
        rendered_manifests[add_mani_name] = add_text.encode("utf-8")

    for m_name, m_bytes in rendered_manifests.items():
        (mani_dir / m_name).write_bytes(m_bytes)

    # 3. Update CN index checksums for all pre-rendered manifests & routed assets, then encrypt `/meta/<plat>.html`
    updated_index: dict[str, IndexedFile] = dict(cn_snapshot.index)

    for m_name, m_bytes in rendered_manifests.items():
        orig = updated_index.get(m_name)
        if orig is not None:
            updated_index[m_name] = IndexedFile(filename=m_name, folder=orig.folder, checksum=_md5_bytes(m_bytes))

    for name, route in routes.items():
        target_md5 = str(route["target"]["md5"]).lower()
        orig = updated_index.get(name)
        if orig is not None:
            updated_index[name] = IndexedFile(filename=name, folder=orig.folder, checksum=target_md5)

    extra_index: dict[str, IndexedFile] = {}
    for idx_name, entry in updated_index.items():
        m = PATCH_NEW_ASSET_RE.match(idx_name)
        if not m:
            continue
        target_name = m.group(2)
        route = routes.get(target_name)
        if route is None:
            continue
        target_md5 = str(route["target"]["md5"]).lower()
        extra_index[idx_name] = IndexedFile(filename=idx_name, folder=entry.folder, checksum=target_md5)
        if target_name not in updated_index:
            extra_index[target_name] = IndexedFile(filename=target_name, folder=entry.folder, checksum=target_md5)
    updated_index.update(extra_index)

    cn_key = REGIONS["cn"].index_key
    encrypted_meta = encode_cdn_index(updated_index, cn_key)
    meta_out_path = meta_dir / f"{platform}.html"
    meta_out_path.write_bytes(encrypted_meta)

    # 4. Link/copy all full `.unity3d` assets into `<out_dir>/<plat>/data/full/` and build compact worker map
    worker_routes: dict[str, dict[str, Any]] = {}
    total_full_bytes = 0
    for name in sorted(routes.keys()):
        route = routes[name]
        rel_path = str(route["target"].get("localPath") or route["proxyTarget"]).lstrip("/")
        src_file = full_dir / rel_path
        if not src_file.is_file():
            raise VerificationError(f"Missing full bundle file for {name}: {src_file}")
        dst_file = plat_dir / rel_path
        _link_or_copy(src_file, dst_file)
        file_size = dst_file.stat().st_size
        expected_size = int(route["target"]["size"])
        if file_size != expected_size:
            raise VerificationError(f"Full bundle size mismatch on {dst_file}: {file_size} != {expected_size}")
        total_full_bytes += file_size
        worker_routes[name] = {
            "r2Key": rel_path,
            "md5": str(route["target"]["md5"]).lower(),
            "size": file_size,
        }

    # 5. Self-verify decrypted `meta/<plat>.html` parity against rendered manifests & routes
    verified_index = decode_cdn_index(meta_out_path.read_bytes(), cn_key)
    for m_name, m_bytes in rendered_manifests.items():
        if m_name in verified_index:
            if verified_index[m_name].checksum != _md5_bytes(m_bytes):
                raise VerificationError(f"Pre-rendered meta/{platform}.html MD5 mismatch for manifest {m_name}")
    for name, info in worker_routes.items():
        if name in verified_index and verified_index[name].checksum != info["md5"]:
            raise VerificationError(f"Pre-rendered meta/{platform}.html MD5 mismatch for asset {name}")

    built_at_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    worker_manifest = {
        "schema": 1,
        "mode": "prerendered-full",
        "platform": platform,
        "built_at_utc": built_at_utc,
        "cn": report["cn"],
        "foreign": report["foreign"],
        "summary": {
            "totalFullAssets": len(worker_routes),
            "totalFullBytes": total_full_bytes,
            "prerenderedManifests": len(rendered_manifests),
            "metaIndexBytes": len(encrypted_meta),
        },
        "manifests": sorted(rendered_manifests.keys()),
        "routes": worker_routes,
    }
    manifest_json_path = plat_dir / "worker-manifest.json"
    manifest_json_path.write_text(
        json.dumps(worker_manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    # 6. Also emit a flat-filename directory (`<out_dir>/<plat>-flat/`) for zero-R2 GitHub Release hosting:
    #    - worker-manifest.json
    #    - meta--<plat>.html
    #    - manifest--<manifest_name>
    #    - <asset_name>.unity3d
    flat_dir = out_dir / f"{platform}-flat"
    flat_dir.mkdir(parents=True, exist_ok=True)
    _link_or_copy(manifest_json_path, flat_dir / "worker-manifest.json")
    _link_or_copy(meta_out_path, flat_dir / f"meta--{platform}.html")
    for m_name in rendered_manifests:
        _link_or_copy(mani_dir / m_name, flat_dir / f"manifest--{m_name}")
    for name, info in worker_routes.items():
        _link_or_copy(plat_dir / info["r2Key"], flat_dir / name)

    return {
        "platform": platform,
        "out_dir": str(plat_dir),
        "flat_dir": str(flat_dir),
        "meta_path": str(meta_out_path),
        "manifest_json": str(manifest_json_path),
        "total_full_assets": len(worker_routes),
        "total_full_bytes": total_full_bytes,
        "prerendered_manifests": len(rendered_manifests),
    }
