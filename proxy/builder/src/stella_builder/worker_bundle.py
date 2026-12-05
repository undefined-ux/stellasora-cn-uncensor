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
WORKER_MANIFEST_SCHEMA = 2
WORKER_MANIFEST_FILENAME = "worker-manifest-v2.json"
LEGACY_WORKER_MANIFEST_FILENAME = "worker-manifest.json"
FOLDER_INDEX_SHARDS = 32


def _md5_bytes(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def folder_index_shard(filename: str, shard_count: int = FOLDER_INDEX_SHARDS) -> int:
    """Deterministic FNV-1a 32-bit shard bucket shared with Cloudflare Worker."""
    h = 0x811C9DC5
    for b in filename.encode("utf-8"):
        h ^= b
        h = (h * 0x01000193) & 0xFFFFFFFF
    return h % shard_count


def _build_sharded_folder_index(
    index: dict[str, IndexedFile],
    shard_count: int = FOLDER_INDEX_SHARDS,
) -> tuple[str, list[tuple[str, bytes]]]:
    """Build compact immutable per-shard JSON maps (`filename -> folder`) for <1ms Worker redirects."""
    buckets: list[dict[str, str]] = [{} for _ in range(shard_count)]
    canonical_pairs: list[str] = []
    for filename, entry in sorted(index.items()):
        if "/" not in entry.folder:
            continue
        buckets[folder_index_shard(filename, shard_count)][filename] = entry.folder
        canonical_pairs.append(f"{filename}\t{entry.folder}")

    folder_rev = hashlib.sha256("\n".join(canonical_pairs).encode("utf-8")).hexdigest()[:12]
    out: list[tuple[str, bytes]] = []
    for shard_id, mapping in enumerate(buckets):
        folders = sorted(set(mapping.values()))
        folder_to_id = {folder: idx for idx, folder in enumerate(folders)}
        payload = {
            "folders": folders,
            "files": {name: folder_to_id[folder] for name, folder in sorted(mapping.items())},
        }
        shard_name = f"cn-folders--{folder_rev}--{shard_id:02x}.json"
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        out.append((shard_name, raw))
    return folder_rev, out


def is_worker_manifest_current(doc: dict[str, Any] | None) -> bool:
    """Return True iff `doc` matches the current immutable schema & sharded folder-index contract."""
    if not isinstance(doc, dict):
        return False
    if doc.get("schema") != WORKER_MANIFEST_SCHEMA:
        return False
    meta_file = doc.get("metaFile")
    if not isinstance(meta_file, dict) or not meta_file.get("r2Key") or not meta_file.get("flatName"):
        return False
    manifests = doc.get("manifests")
    manifest_files = doc.get("manifestFiles")
    if not isinstance(manifests, list) or not isinstance(manifest_files, dict):
        return False
    for m_name in manifests:
        ref = manifest_files.get(m_name)
        if not isinstance(ref, dict) or not ref.get("r2Key") or not ref.get("flatName"):
            return False
    fi = doc.get("folderIndex")
    if not isinstance(fi, dict):
        return False
    if (
        fi.get("shards") != FOLDER_INDEX_SHARDS
        or fi.get("hash") != "fnv1a32"
        or not fi.get("rev")
        or not fi.get("r2Prefix")
        or not fi.get("flatPrefix")
    ):
        return False
    routes = doc.get("routes")
    if not isinstance(routes, dict):
        return False
    for route in routes.values():
        if not isinstance(route, dict) or not route.get("r2Key") or not route.get("flatName"):
            return False
    return True


def extract_worker_manifest_assets(doc: dict[str, Any] | None) -> tuple[set[str], set[str]]:
    """
    Return `(flat_names, r2_keys)` referenced by a `worker-manifest.json` (v1 or v2) so rolling
    publishes can retain N-1 generation artifacts while isolates drain old manifests.
    """
    flat_names: set[str] = set()
    r2_keys: set[str] = set()
    if not isinstance(doc, dict):
        return flat_names, r2_keys

    platform = str(doc.get("platform") or "and")

    meta_file = doc.get("metaFile")
    if isinstance(meta_file, dict):
        if meta_file.get("flatName"):
            flat_names.add(str(meta_file["flatName"]))
        if meta_file.get("r2Key"):
            r2_keys.add(str(meta_file["r2Key"]).lstrip("/"))
    else:
        flat_names.add(f"meta--{platform}.html")
        r2_keys.add(f"meta/{platform}.html")

    manifest_files = doc.get("manifestFiles")
    if isinstance(manifest_files, dict) and manifest_files:
        for ref in manifest_files.values():
            if isinstance(ref, dict):
                if ref.get("flatName"):
                    flat_names.add(str(ref["flatName"]))
                if ref.get("r2Key"):
                    r2_keys.add(str(ref["r2Key"]).lstrip("/"))
    elif isinstance(doc.get("manifests"), list):
        for m_name in doc["manifests"]:
            flat_names.add(f"manifest--{m_name}")
            r2_keys.add(f"manifests/{m_name}")

    routes = doc.get("routes")
    if isinstance(routes, dict):
        for name, route in routes.items():
            if not isinstance(route, dict):
                continue
            flat_names.add(str(route.get("flatName") or name))
            if route.get("r2Key"):
                r2_keys.add(str(route["r2Key"]).lstrip("/"))

    fi = doc.get("folderIndex")
    if isinstance(fi, dict):
        shards = fi.get("shards")
        if isinstance(shards, int) and shards > 0:
            flat_prefix = str(fi.get("flatPrefix") or "cn-folders-")
            r2_prefix = str(fi.get("r2Prefix") or "folders").strip("/")
            for shard_id in range(shards):
                shard_file = f"{flat_prefix}{shard_id:02x}.json"
                flat_names.add(shard_file)
                r2_keys.add(f"{r2_prefix}/{shard_file}" if r2_prefix else shard_file)

    return flat_names, r2_keys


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


def _rewrite_patch_manifest(
    original: str,
    routes: dict[str, dict[str, Any]],
    patch_ver: int = 0,
    is_latest_patch: bool = False,
) -> tuple[str, int, int, list[str]]:
    """
    Rewrite a CN incremental patch manifest (`p_k_m.ss_<plat>.mani`):
    - On intermediate patches (`k < K`): strip `p_k_u.<routed>` BSDIFF40 directives (since `p_K_m`
      always executes last and delivers full `p_K_n.<routed>` bundles with client-side MD5 dedup),
      and rewrite existing `p_k_n.<routed>` lines to target MD5/size.
    - On the latest patch (`k == K`): convert `p_K_u.<routed>` to full `p_K_n.<routed>|md5|size|0|N`,
      rewrite existing `p_K_n.<routed>` lines, AND inject `p_K_n.<routed>` directives for every
      routed asset present in `p_K_m` that wasn't already covered (ensuring INTL-only updates and
      builder strategy changes are always synced during OTA).

    Returns `(rewritten_text, patch_count, total_patch_bytes, emitted_new_patch_targets)`.
    """
    lines = original.split("\n")
    has_crlf = any(ln.endswith("\r") for ln in lines)
    eol_cr = "\r" if has_crlf else ""

    present_assets: set[str] = set()
    deleted_assets: set[str] = set()
    for line in lines:
        stripped = line.rstrip("\r")
        if not stripped:
            continue
        if stripped.startswith("$BIN_DIFF_PATCH_FILE:"):
            spec = stripped[len("$BIN_DIFF_PATCH_FILE:") :]
            parts = spec.split("|")
            m = PATCH_ASSET_RE.match(parts[0]) if parts else None
            if m and m.group(2).lower() == "d":
                deleted_assets.add(m.group(3))
            continue
        if stripped.startswith("$"):
            continue
        sep = stripped.find("|")
        if sep > 0:
            present_assets.add(stripped[:sep])

    out: list[str] = []
    patch_count = 0
    total_patch_bytes = 0
    emitted_new_targets: set[str] = set()
    last_header_idx = -1

    for line in lines:
        stripped = line.rstrip("\r")
        if stripped.startswith("$BIN_DIFF_PATCH_FILE:"):
            spec = stripped[len("$BIN_DIFF_PATCH_FILE:") :]
            parts = spec.split("|")
            patch_name = parts[0] if parts else ""
            m = PATCH_ASSET_RE.match(patch_name)
            p_num = int(m.group(1)) if m else patch_ver
            op_char = m.group(2).lower() if m else ""
            target_name = m.group(3) if m else ""
            route = routes.get(target_name) if target_name else None

            if route is not None:
                target = route["target"]
                target_md5 = str(target["md5"]).lower()
                target_size = int(target["size"])
                if op_char == "u":
                    if is_latest_patch and p_num > 0:
                        if target_name not in emitted_new_targets:
                            rebuilt = f"$BIN_DIFF_PATCH_FILE:p_{p_num}_n.{target_name}|{target_md5}|{target_size}|0|N"
                            out.append(f"{rebuilt}\r" if line.endswith("\r") else rebuilt)
                            last_header_idx = len(out) - 1
                            emitted_new_targets.add(target_name)
                            patch_count += 1
                            total_patch_bytes += target_size
                    continue
                if op_char == "n":
                    if target_name in emitted_new_targets:
                        continue
                    if len(parts) >= 3:
                        parts[1] = target_md5
                        parts[2] = str(target_size)
                    rebuilt = "$BIN_DIFF_PATCH_FILE:" + "|".join(parts)
                    out.append(f"{rebuilt}\r" if line.endswith("\r") else rebuilt)
                    last_header_idx = len(out) - 1
                    emitted_new_targets.add(target_name)
                    patch_count += 1
                    total_patch_bytes += target_size
                    continue

            out.append(line)
            last_header_idx = len(out) - 1
            patch_count += 1
            if len(parts) >= 3 and parts[2].isdigit():
                total_patch_bytes += int(parts[2])
            continue

        if stripped.startswith("$"):
            out.append(line)
            last_header_idx = len(out) - 1
            continue

        out.append(_rewrite_asset_line(line, routes))

    if is_latest_patch and patch_ver > 0:
        injected_lines: list[str] = []
        for name in sorted(routes.keys()):
            if name in emitted_new_targets or name in deleted_assets or name not in present_assets:
                continue
            target = routes[name]["target"]
            target_md5 = str(target["md5"]).lower()
            target_size = int(target["size"])
            injected_lines.append(
                f"$BIN_DIFF_PATCH_FILE:p_{patch_ver}_n.{name}|{target_md5}|{target_size}|0|N{eol_cr}"
            )
            emitted_new_targets.add(name)
            patch_count += 1
            total_patch_bytes += target_size
        if injected_lines:
            insert_at = last_header_idx + 1
            out[insert_at:insert_at] = injected_lines

    return "\n".join(out), patch_count, total_patch_bytes, sorted(emitted_new_targets)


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
    folders_dir = plat_dir / "folders"
    full_out_dir = plat_dir / "data" / "full"
    meta_dir.mkdir(parents=True, exist_ok=True)
    mani_dir.mkdir(parents=True, exist_ok=True)
    folders_dir.mkdir(parents=True, exist_ok=True)
    full_out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Pre-rewrite patch manifests first so `$BIN_DIFF_PATCH_INFO` in main manifest is exact
    patch_ver = cn_snapshot.base_manifest.bin_diff_patch_ver
    patch_stats: dict[int, tuple[int, int]] = {}
    rendered_manifests: dict[str, bytes] = {}
    emitted_patch_new_by_ver: dict[int, list[str]] = {}

    for k in range(1, patch_ver + 1):
        p_name = f"p_{k}_m.{main_mani_name}"
        raw = cn_snapshot.raw_manifests.get(p_name)
        if raw is None:
            continue
        text, p_count, p_bytes, emitted_new = _rewrite_patch_manifest(
            raw.decode("utf-8"),
            routes,
            patch_ver=k,
            is_latest_patch=(k == patch_ver),
        )
        patch_stats[k] = (p_count, p_bytes)
        rendered_manifests[p_name] = text.encode("utf-8")
        if emitted_new:
            emitted_patch_new_by_ver[k] = emitted_new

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

    manifest_files: dict[str, dict[str, Any]] = {}
    manifest_hashes: dict[str, str] = {}
    for m_name, m_bytes in sorted(rendered_manifests.items()):
        m_md5 = _md5_bytes(m_bytes)
        m_h12 = m_md5[:12]
        m_r2_key = f"manifests/{m_h12}--{m_name}"
        m_flat_name = f"manifest--{m_h12}--{m_name}"
        (plat_dir / m_r2_key).write_bytes(m_bytes)
        manifest_hashes[m_name] = m_md5
        manifest_files[m_name] = {
            "r2Key": m_r2_key,
            "flatName": m_flat_name,
            "md5": m_md5,
            "size": len(m_bytes),
        }

    # 3. Update CN index checksums for all pre-rendered manifests & routed assets, then encrypt `/meta/<plat>.html`
    updated_index: dict[str, IndexedFile] = dict(cn_snapshot.index)

    for m_name, m_md5 in manifest_hashes.items():
        orig = updated_index.get(m_name)
        if orig is not None:
            updated_index[m_name] = IndexedFile(filename=m_name, folder=orig.folder, checksum=m_md5)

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

    # Ensure every synthetic/converted `p_k_n.<name>` emitted in rewritten patch manifests exists in `/meta/<plat>.html`
    for k, target_names in emitted_patch_new_by_ver.items():
        patch_mani_entry = updated_index.get(f"p_{k}_m.{main_mani_name}")
        fallback_folder = patch_mani_entry.folder if patch_mani_entry is not None else ""
        for target_name in target_names:
            route = routes.get(target_name)
            if route is None:
                continue
            target_md5 = str(route["target"]["md5"]).lower()
            p_new_name = f"p_{k}_n.{target_name}"
            base_entry = updated_index.get(p_new_name) or updated_index.get(target_name) or extra_index.get(target_name)
            folder = base_entry.folder if base_entry is not None else fallback_folder
            extra_index[p_new_name] = IndexedFile(filename=p_new_name, folder=folder, checksum=target_md5)
    updated_index.update(extra_index)

    cn_key = REGIONS["cn"].index_key
    encrypted_meta = encode_cdn_index(updated_index, cn_key)
    meta_md5 = _md5_bytes(encrypted_meta)
    meta_r2_key = f"meta/{meta_md5[:12]}--{platform}.html"
    meta_flat_name = f"meta--{meta_md5[:12]}--{platform}.html"
    meta_out_path = plat_dir / meta_r2_key
    meta_out_path.write_bytes(encrypted_meta)

    # 4. Link/copy all full `.unity3d` assets into immutable content-addressed paths under `<out_dir>/<plat>/data/full/`
    worker_routes: dict[str, dict[str, Any]] = {}
    total_full_bytes = 0
    for name in sorted(routes.keys()):
        route = routes[name]
        src_rel_path = str(route["target"].get("localPath") or route["proxyTarget"]).lstrip("/")
        src_file = full_dir / src_rel_path
        if not src_file.is_file():
            raise VerificationError(f"Missing full bundle file for {name}: {src_file}")
        target_md5 = str(route["target"]["md5"]).lower()
        r2_key = f"data/full/{target_md5[:12]}--{name}"
        flat_name = f"asset--{target_md5[:12]}--{name}"
        dst_file = plat_dir / r2_key
        _link_or_copy(src_file, dst_file)
        file_size = dst_file.stat().st_size
        expected_size = int(route["target"]["size"])
        if file_size != expected_size:
            raise VerificationError(f"Full bundle size mismatch on {dst_file}: {file_size} != {expected_size}")
        total_full_bytes += file_size
        worker_routes[name] = {
            "r2Key": r2_key,
            "flatName": flat_name,
            "md5": target_md5,
            "size": file_size,
        }

    # 5. Self-verify decrypted `meta/<h12>--<plat>.html` parity against rendered manifests & routes
    verified_index = decode_cdn_index(meta_out_path.read_bytes(), cn_key)
    for m_name, m_md5 in manifest_hashes.items():
        if m_name in verified_index:
            if verified_index[m_name].checksum != m_md5:
                raise VerificationError(f"Pre-rendered meta/{platform}.html MD5 mismatch for manifest {m_name}")
    for name, info in worker_routes.items():
        if name in verified_index and verified_index[name].checksum != info["md5"]:
            raise VerificationError(f"Pre-rendered meta/{platform}.html MD5 mismatch for asset {name}")

    # 5b. Emit immutable sharded CN CDN folder index (`filename -> <ver>/<folder_hash>`) so flat LocalResServerUrl
    #     requests (`//and/<file>`) redirect to exact AliyunOSS `/res/<plat>/<ver>/<hash>/<file>` paths.
    folder_rev, folder_shards = _build_sharded_folder_index(updated_index, FOLDER_INDEX_SHARDS)
    total_folder_entries = 0
    for shard_name, shard_bytes in folder_shards:
        (folders_dir / shard_name).write_bytes(shard_bytes)
        parsed_shard = json.loads(shard_bytes.decode("utf-8"))
        shard_folders = parsed_shard["folders"]
        for fname, fidx in parsed_shard["files"].items():
            if shard_folders[fidx] != updated_index[fname].folder:
                raise VerificationError(f"Folder shard verification mismatch for {fname}")
        total_folder_entries += len(parsed_shard["files"])

    built_at_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    worker_manifest = {
        "schema": WORKER_MANIFEST_SCHEMA,
        "mode": "prerendered-full",
        "platform": platform,
        "built_at_utc": built_at_utc,
        "metaMd5": meta_md5,
        "metaFile": {
            "r2Key": meta_r2_key,
            "flatName": meta_flat_name,
            "md5": meta_md5,
            "size": len(encrypted_meta),
        },
        "cn": report["cn"],
        "foreign": report["foreign"],
        "summary": {
            "totalFullAssets": len(worker_routes),
            "totalFullBytes": total_full_bytes,
            "prerenderedManifests": len(rendered_manifests),
            "metaIndexBytes": len(encrypted_meta),
            "folderIndexShards": FOLDER_INDEX_SHARDS,
            "folderIndexEntries": total_folder_entries,
        },
        "folderIndex": {
            "shards": FOLDER_INDEX_SHARDS,
            "hash": "fnv1a32",
            "rev": folder_rev,
            "totalEntries": total_folder_entries,
            "r2Prefix": "folders",
            "flatPrefix": f"cn-folders--{folder_rev}--",
        },
        "manifests": sorted(rendered_manifests.keys()),
        "manifestHashes": manifest_hashes,
        "manifestFiles": manifest_files,
        "routes": worker_routes,
    }
    manifest_json_path = plat_dir / WORKER_MANIFEST_FILENAME
    manifest_json_path.write_text(
        json.dumps(worker_manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    # 6. Also emit an immutable flat-filename directory (`<out_dir>/<plat>-flat/`) for zero-R2 GitHub Release hosting:
    #    - worker-manifest-v2.json (dedicated v2 atomic cutover pointer, leaving legacy v1 worker-manifest.json intact)
    #    - meta--<h12>--<plat>.html
    #    - manifest--<h12>--<manifest_name>
    #    - cn-folders--<rev>--00.json .. cn-folders--<rev>--1f.json
    #    - asset--<h12>--<asset_name>.unity3d
    flat_dir = out_dir / f"{platform}-flat"
    flat_dir.mkdir(parents=True, exist_ok=True)
    _link_or_copy(manifest_json_path, flat_dir / WORKER_MANIFEST_FILENAME)
    _link_or_copy(meta_out_path, flat_dir / meta_flat_name)
    for m_name, m_ref in manifest_files.items():
        _link_or_copy(plat_dir / m_ref["r2Key"], flat_dir / m_ref["flatName"])
    for shard_name, _ in folder_shards:
        _link_or_copy(folders_dir / shard_name, flat_dir / shard_name)
    for name, info in worker_routes.items():
        _link_or_copy(plat_dir / info["r2Key"], flat_dir / info["flatName"])

    return {
        "platform": platform,
        "out_dir": str(plat_dir),
        "flat_dir": str(flat_dir),
        "meta_path": str(meta_out_path),
        "manifest_json": str(manifest_json_path),
        "manifest_filename": WORKER_MANIFEST_FILENAME,
        "total_full_assets": len(worker_routes),
        "total_full_bytes": total_full_bytes,
        "prerendered_manifests": len(rendered_manifests),
        "folder_index_shards": FOLDER_INDEX_SHARDS,
        "folder_index_entries": total_folder_entries,
        "folder_index_rev": folder_rev,
    }
