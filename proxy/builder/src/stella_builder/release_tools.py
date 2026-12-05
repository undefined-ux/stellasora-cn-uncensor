"""Periodic CDN update detection and GitHub Release packaging helpers."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil
from typing import Any
import zipfile

from .pipeline import ScanResult, verify_output_dir
from .worker_bundle import is_worker_manifest_current

PLATFORM_LABELS: dict[str, str] = {
    "and": "android",
    "win": "windows",
    "ios": "ios",
}

PRECOMPRESSED_SUFFIXES = {".unity3d", ".sspatch", ".png", ".jpg", ".jpeg", ".webp", ".zip", ".gz"}


def _sanitize_tag_part(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", value.strip()).strip("-")
    return cleaned or "unknown"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _format_bytes(size: int) -> str:
    units = ("B", "KiB", "MiB", "GiB")
    val = float(size)
    for unit in units:
        if val < 1024.0 or unit == units[-1]:
            return f"{val:.2f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{size} B"


def compute_candidates_sha256(scan: ScanResult) -> str:
    """Compute a deterministic SHA-256 fingerprint over all art diff candidates and their patch chains."""
    canonical_items = [
        {
            "name": c.name,
            "family": c.family,
            "layer": c.layer,
            "cn_md5": c.cn_state.latest_entry.md5,
            "cn_size": c.cn_state.latest_entry.size,
            "cn_steps": [[s.op, s.patch_filename, s.target_md5] for s in c.cn_state.patch_steps],
            "intl_md5": c.foreign_state.latest_entry.md5,
            "intl_size": c.foreign_state.latest_entry.size,
            "intl_steps": [[s.op, s.patch_filename, s.target_md5] for s in c.foreign_state.patch_steps],
        }
        for c in sorted(scan.candidates, key=lambda x: x.name)
    ]
    payload = json.dumps(canonical_items, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _worker_manifest_matches_target(
    doc: dict[str, Any] | None,
    cn_latest_res_ver: str,
    intl_latest_res_ver: str,
) -> bool:
    if not is_worker_manifest_current(doc):
        return False
    assert isinstance(doc, dict)
    cn_doc = doc.get("cn")
    foreign_doc = doc.get("foreign")
    if not isinstance(cn_doc, dict) or not isinstance(foreign_doc, dict):
        return False
    return (
        str(cn_doc.get("latestResVer") or "") == str(cn_latest_res_ver)
        and str(foreign_doc.get("latestResVer") or "") == str(intl_latest_res_ver)
    )


def evaluate_update(
    scan: ScanResult,
    prev_meta: dict[str, Any] | None = None,
    force: bool = False,
    prev_worker_manifest: dict[str, Any] | None = None,
    require_worker_schema: bool = False,
    prev_r2_worker_manifest: dict[str, Any] | None = None,
    require_r2_worker_schema: bool = False,
) -> dict[str, Any]:
    """Compare a fresh CDN scan against previous `release-meta.json` and worker manifest schemas."""
    cn_game_ver = scan.cn_snapshot.latest_manifest.game_ver or scan.cn_snapshot.base_manifest.game_ver
    cn_base_res_ver = scan.cn_snapshot.base_manifest.res_ver
    cn_latest_res_ver = scan.cn_snapshot.latest_manifest.res_ver
    cn_patch_count = scan.cn_snapshot.base_manifest.bin_diff_patch_ver

    intl_game_ver = scan.foreign_snapshot.latest_manifest.game_ver or scan.foreign_snapshot.base_manifest.game_ver
    intl_base_res_ver = scan.foreign_snapshot.base_manifest.res_ver
    intl_latest_res_ver = scan.foreign_snapshot.latest_manifest.res_ver
    intl_patch_count = scan.foreign_snapshot.base_manifest.bin_diff_patch_ver

    candidates_sha256 = compute_candidates_sha256(scan)

    base_tag = (
        f"patch-{scan.platform}-v{_sanitize_tag_part(cn_game_ver)}"
        f"-cn{_sanitize_tag_part(cn_latest_res_ver)}"
        f"-intl{_sanitize_tag_part(intl_latest_res_ver)}"
    )

    changed_fields: list[str] = []
    if prev_meta is not None:
        prev_cn = prev_meta.get("cn", {}) if isinstance(prev_meta.get("cn"), dict) else {}
        prev_foreign = prev_meta.get("foreign", {}) if isinstance(prev_meta.get("foreign"), dict) else {}

        comparisons = [
            ("cn.game_ver", cn_game_ver, prev_cn.get("game_ver")),
            ("cn.latest_res_ver", cn_latest_res_ver, prev_cn.get("latest_res_ver")),
            ("cn.patch_count", cn_patch_count, prev_cn.get("patch_count")),
            ("foreign.latest_res_ver", intl_latest_res_ver, prev_foreign.get("latest_res_ver")),
            ("foreign.patch_count", intl_patch_count, prev_foreign.get("patch_count")),
            ("candidates_sha256", candidates_sha256, prev_meta.get("candidates_sha256")),
        ]
        for field_name, cur_val, prev_val in comparisons:
            if cur_val != prev_val:
                changed_fields.append(field_name)

    if require_worker_schema and not _worker_manifest_matches_target(
        prev_worker_manifest, cn_latest_res_ver, intl_latest_res_ver
    ):
        changed_fields.append("worker_manifest_format")

    if require_r2_worker_schema and not _worker_manifest_matches_target(
        prev_r2_worker_manifest, cn_latest_res_ver, intl_latest_res_ver
    ):
        changed_fields.append("r2_worker_manifest_format")

    if force:
        needs_update = True
        reason = "forced"
    elif prev_meta is None:
        needs_update = True
        reason = "no_previous_release"
    elif changed_fields:
        needs_update = True
        reason = "changed:" + ",".join(changed_fields)
    else:
        needs_update = False
        reason = "up_to_date"

    tag = base_tag
    if (
        not force
        and prev_meta is not None
        and needs_update
        and prev_meta.get("tag") == base_tag
        and "candidates_sha256" in changed_fields
    ):
        tag = f"{base_tag}-{candidates_sha256[:8]}"

    return {
        "needs_update": needs_update,
        "reason": reason,
        "changed_fields": changed_fields,
        "tag": tag,
        "platform": scan.platform,
        "cn": {
            "game_ver": cn_game_ver,
            "base_res_ver": cn_base_res_ver,
            "latest_res_ver": cn_latest_res_ver,
            "patch_count": cn_patch_count,
            "total_manifest_assets": len(scan.cn_snapshot.assets),
        },
        "foreign": {
            "region": scan.foreign_snapshot.region,
            "game_ver": intl_game_ver,
            "base_res_ver": intl_base_res_ver,
            "latest_res_ver": intl_latest_res_ver,
            "patch_count": intl_patch_count,
            "total_manifest_assets": len(scan.foreign_snapshot.assets),
        },
        "candidates_sha256": candidates_sha256,
        "candidate_count": len(scan.candidates),
        "non_art_diff_count": len(scan.non_art_diffs),
        "cn_only_art_count": len(scan.cn_only_art),
        "previous_tag": prev_meta.get("tag") if isinstance(prev_meta, dict) else None,
        "checked_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def write_github_outputs(check_result: dict[str, Any], github_output_path: Path) -> None:
    """Append key-value outputs in GitHub Actions `$GITHUB_OUTPUT` format."""
    lines = [
        f"needs_update={'true' if check_result['needs_update'] else 'false'}",
        f"reason={check_result['reason']}",
        f"tag={check_result['tag']}",
        f"platform={check_result['platform']}",
        f"cn_game_ver={check_result['cn']['game_ver']}",
        f"cn_latest_res_ver={check_result['cn']['latest_res_ver']}",
        f"intl_latest_res_ver={check_result['foreign']['latest_res_ver']}",
        f"candidates_sha256={check_result['candidates_sha256']}",
        f"candidate_count={check_result['candidate_count']}",
    ]
    with github_output_path.open("a", encoding="utf-8", newline="\n") as f:
        for line in lines:
            f.write(line + "\n")


def _zip_directory(src_dir: Path, zip_path: Path, include_files: list[Path]) -> None:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = zip_path.with_suffix(zip_path.suffix + ".tmp")
    if tmp_path.exists():
        tmp_path.unlink()
    with zipfile.ZipFile(tmp_path, mode="w", allowZip64=True) as zf:
        for file_path in sorted(include_files, key=lambda p: p.relative_to(src_dir).as_posix()):
            arcname = file_path.relative_to(src_dir).as_posix()
            compress_type = (
                zipfile.ZIP_STORED
                if file_path.suffix.lower() in PRECOMPRESSED_SUFFIXES
                else zipfile.ZIP_DEFLATED
            )
            compresslevel = None if compress_type == zipfile.ZIP_STORED else 1
            zf.write(file_path, arcname=arcname, compress_type=compress_type, compresslevel=compresslevel)
    tmp_path.replace(zip_path)


def _collect_files(base_dir: Path, top_names: list[str]) -> list[Path]:
    files: list[Path] = []
    for name in top_names:
        target = base_dir / name
        if target.is_file():
            files.append(target)
        elif target.is_dir():
            for child in target.rglob("*"):
                if child.is_file():
                    files.append(child)
    return files


def package_release_artifacts(
    diff_dir: Path,
    full_dir: Path,
    out_dir: Path,
    tag: str | None = None,
    candidates_sha256: str | None = None,
    discover_dir: Path | None = None,
    verify: bool = True,
) -> dict[str, Any]:
    """
    Package verified `proxy-delta` (diff) and `full-pack` (full) build directories into
    GitHub Release assets, standalone `routes-*.db`, `release-meta.json`, `SHA256SUMS.txt`,
    and `release-notes.md`.
    """
    if verify:
        verify_output_dir(diff_dir)
        verify_output_dir(full_dir)

    diff_report = json.loads((diff_dir / "build-report.json").read_text(encoding="utf-8"))
    full_report = json.loads((full_dir / "build-report.json").read_text(encoding="utf-8"))

    platform = diff_report["platform"]
    if full_report["platform"] != platform:
        raise ValueError(f"Platform mismatch: diff={platform}, full={full_report['platform']}")
    if diff_report["cn"]["latestResVer"] != full_report["cn"]["latestResVer"]:
        raise ValueError(
            f"CN latestResVer mismatch between diff ({diff_report['cn']['latestResVer']}) "
            f"and full ({full_report['cn']['latestResVer']})"
        )
    if diff_report["foreign"]["latestResVer"] != full_report["foreign"]["latestResVer"]:
        raise ValueError(
            f"Foreign latestResVer mismatch between diff ({diff_report['foreign']['latestResVer']}) "
            f"and full ({full_report['foreign']['latestResVer']})"
        )

    plat_label = PLATFORM_LABELS.get(platform, platform)
    cn_info = diff_report["cn"]
    foreign_info = diff_report["foreign"]
    cn_game_ver = str(cn_info["gameVersion"])
    cn_latest_res_ver = str(cn_info["latestResVer"])
    intl_latest_res_ver = str(foreign_info["latestResVer"])

    resolved_tag = tag or (
        f"patch-{platform}-v{_sanitize_tag_part(cn_game_ver)}"
        f"-cn{_sanitize_tag_part(cn_latest_res_ver)}"
        f"-intl{_sanitize_tag_part(intl_latest_res_ver)}"
    )
    version_slug = f"v{_sanitize_tag_part(cn_game_ver)}-cn{_sanitize_tag_part(cn_latest_res_ver)}"

    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Diff archive (routes.db + proxy-routes.json + build-report.json + deltas/)
    diff_zip_name = f"stellasora-{plat_label}-diff-{version_slug}.zip"
    diff_files = _collect_files(diff_dir, ["routes.db", "proxy-routes.json", "build-report.json", "deltas"])
    _zip_directory(diff_dir, out_dir / diff_zip_name, diff_files)

    # 2. Full archive (routes.db + proxy-routes.json + build-report.json + data/)
    full_zip_name = f"stellasora-{plat_label}-full-{version_slug}.zip"
    full_files = _collect_files(full_dir, ["routes.db", "proxy-routes.json", "build-report.json", "data"])
    _zip_directory(full_dir, out_dir / full_zip_name, full_files)

    # 3. Standalone routes.db files
    diff_db_name = f"routes-{plat_label}-diff.db"
    full_db_name = f"routes-{plat_label}-full.db"
    shutil.copy2(diff_dir / "routes.db", out_dir / diff_db_name)
    shutil.copy2(full_dir / "routes.db", out_dir / full_db_name)

    packaged_names = [diff_zip_name, full_zip_name, diff_db_name, full_db_name]

    # 4. Optional discovery reports
    if discover_dir is not None:
        for report_name in ("discover-report.md", "discover-report.json"):
            src = discover_dir / report_name
            if src.is_file():
                shutil.copy2(src, out_dir / report_name)
                packaged_names.append(report_name)

    if not candidates_sha256:
        fallback_items = [
            {
                "name": t["name"],
                "official_md5": t["official"]["md5"],
                "post_md5": t["post"]["md5"],
            }
            for t in sorted(diff_report.get("targets", []), key=lambda x: x["name"])
        ]
        candidates_sha256 = hashlib.sha256(
            json.dumps(fallback_items, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    asset_records = [
        {
            "name": name,
            "size": (out_dir / name).stat().st_size,
            "sha256": _sha256_file(out_dir / name),
        }
        for name in packaged_names
    ]

    built_at_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    release_meta: dict[str, Any] = {
        "schema": 1,
        "tag": resolved_tag,
        "platform": platform,
        "platform_label": plat_label,
        "built_at_utc": built_at_utc,
        "candidates_sha256": candidates_sha256,
        "cn": {
            "game_ver": cn_game_ver,
            "base_res_ver": str(cn_info["baseResVer"]),
            "latest_res_ver": cn_latest_res_ver,
            "patch_count": int(cn_info["patchCount"]),
            "total_manifest_assets": int(cn_info["totalManifestAssets"]),
        },
        "foreign": {
            "region": str(foreign_info["region"]),
            "game_ver": str(foreign_info["gameVersion"]),
            "base_res_ver": str(foreign_info["baseResVer"]),
            "latest_res_ver": intl_latest_res_ver,
            "patch_count": int(foreign_info["patchCount"]),
            "total_manifest_assets": int(foreign_info["totalManifestAssets"]),
        },
        "diff": diff_report["summary"],
        "full": full_report["summary"],
        "assets": asset_records,
    }

    meta_path = out_dir / "release-meta.json"
    meta_path.write_text(json.dumps(release_meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")

    # 5. SHA256SUMS.txt (covers all packaged artifacts + release-meta.json)
    checksum_targets = packaged_names + ["release-meta.json"]
    checksum_lines = [f"{_sha256_file(out_dir / name)}  {name}" for name in checksum_targets]
    sums_path = out_dir / "SHA256SUMS.txt"
    sums_path.write_text("\n".join(checksum_lines) + "\n", encoding="utf-8", newline="\n")

    # 6. release-notes.md
    diff_sum = diff_report["summary"]
    full_sum = full_report["summary"]
    asset_by_name = {a["name"]: a for a in asset_records}

    notes_lines = [
        f"## {plat_label.title()} 反和谐补丁与路由库 (`{resolved_tag}`)",
        "",
        "### 版本信息",
        "",
        "| 区域 | GAME_VER | Base RES_VER | Latest RES_VER | 增量补丁数 | 清单资源数 |",
        "| :--- | :--- | :--- | :--- | ---: | ---: |",
        f"| 国服 (CN) | `{cn_game_ver}` | `{cn_info['baseResVer']}` | `{cn_latest_res_ver}` | {cn_info['patchCount']} | {cn_info['totalManifestAssets']} |",
        f"| 国际服 ({foreign_info['region'].upper()}) | `{foreign_info['gameVersion']}` | `{foreign_info['baseResVer']}` | `{intl_latest_res_ver}` | {foreign_info['patchCount']} | {foreign_info['totalManifestAssets']} |",
        "",
        "### 产物清单（Android 端 Diff / 完整 Patch）",
        "",
        "| 文件 | 类型 | 大小 | 说明 |",
        "| :--- | :--- | ---: | :--- |",
        (
            f"| `{diff_zip_name}` | **Android Diff 差分包** | {_format_bytes(asset_by_name[diff_zip_name]['size'])} | "
            f"包含 `routes.db` + `deltas/*.sspatch`（alias={diff_sum['byAction'].get('alias', 0)}，"
            f"delta={diff_sum['byAction'].get('delta', 0)}，适合内置到 APK 或轻量更新） |"
        ),
        (
            f"| `{full_zip_name}` | **Android 完整 Patch 包** | {_format_bytes(asset_by_name[full_zip_name]['size'])} | "
            f"包含 `routes.db` + 全部 {full_sum['totalTargets']} 个完整 `.unity3d`（`data/full/` + `manifest.tsv` + `restore-profile.json`，无需访问国际服 CDN） |"
        ),
        (
            f"| `{diff_db_name}` | Diff 路由库 | {_format_bytes(asset_by_name[diff_db_name]['size'])} | "
            "Android Diff 模式独立 SQLite `routes.db` |"
        ),
        (
            f"| `{full_db_name}` | 完整包路由库 | {_format_bytes(asset_by_name[full_db_name]['size'])} | "
            "Android 完整包模式独立 SQLite `routes.db` |"
        ),
        "| `release-meta.json` | 版本元数据 | — | 自动检测更新使用的版本与指纹信息 |",
        "| `SHA256SUMS.txt` | 校验文件 | — | 所有产物的 SHA-256 校验和 |",
        "",
        "### 构建与校验摘要",
        "",
        f"- **全部校验通过**：Diff=`{diff_sum['allVerificationsPassed']}`，Full=`{full_sum['allVerificationsPassed']}`",
        f"- **覆盖目标数**：{diff_sum['totalTargets']} 个资源包（IR={diff_sum['byLayer'].get('IR', 0)}，PS={diff_sum['byLayer'].get('PS', 0)}），跳过无差异/例外候选 {diff_sum['skippedCandidates']} 个",
        f"- **披露例外条数**：{diff_sum['exceptionCount']}（详情见压缩包内 `build-report.json`）",
        f"- **候选指纹 (`candidates_sha256`)**：`{candidates_sha256}`",
        f"- **构建时间 (UTC)**：`{built_at_utc}`",
        "",
        "### 使用方式",
        "",
        "- **Android 反代 App（轻量差分模式）**：下载 `stellasora-android-diff-*.zip` 解压至 `app/src/main/assets/proxy/` 后构建 APK（包含 `routes.db` 与 `deltas/`）。",
        "- **Android 反代 App（离线完整模式）**：下载 `stellasora-android-full-*.zip`，其 `routes.db` 与 `data/full/*.unity3d` 同样可放入 `assets/proxy/` 作为全本地覆盖层使用，也可直接作为离线完整补丁包使用。",
    ]
    notes_path = out_dir / "release-notes.md"
    notes_path.write_text("\n".join(notes_lines) + "\n", encoding="utf-8", newline="\n")

    return {
        "tag": resolved_tag,
        "meta_path": str(meta_path),
        "sums_path": str(sums_path),
        "notes_path": str(notes_path),
        "assets": checksum_targets,
    }
