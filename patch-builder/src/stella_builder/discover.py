"""Deterministic multi-stage discovery funnel for unknown/unclassified art asset differences."""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
import fnmatch
import math
import json
from pathlib import Path
import re
import threading
from typing import Any, Callable

from PIL import Image, ImageChops, ImageDraw
import UnityPy

from .cdn import PLATFORMS, CdnClient, IndexedFile, RegionSnapshot
from .classifier import classify_bundle_family
from .unity_fs import TextureInfo, inspect_container_paths, inspect_textures

NON_ART_FILENAMES = {
    "and.unity3d",
    "win.unity3d",
    "ios.unity3d",
    "font.unity3d",
    "shader.unity3d",
    "res_meta.unity3d",
    "audio.unity3d",
    "global.unity3d",
}

NON_ART_PREFIXES = (
    "audio_",
    "shader_",
)

# Deterministic UI / localization / font / VFX noise patterns for unknown-bundle triage
UI_LOCALIZATION_SUBSTRINGS = (
    "spriteatlas_language",
    "spriteatlas_tab",
    "spriteatlas_db",
    "spriteatlas_rare",
    "spriteatlas_ico",
    "spriteatlas_joystick",
    "_lang",
    "dictionary_",
    "liberationsans",
    "sdf atlas",
    "title_logo",
    "fx_ui_",
)

BBOX_DIFF_THRESHOLD = 8


@dataclass(frozen=True)
class VisualDiffMetrics:
    cn_size: tuple[int, int]
    foreign_size: tuple[int, int]
    resized_for_compare: bool
    mean_abs_diff: float
    max_abs_diff: int
    psnr_db: float
    changed_pixel_ratio: float
    changed_bbox: tuple[int, int, int, int] | None  # (x0, y0, x1, y1)
    bbox_area_ratio: float


@dataclass
class TextureDiscoveryItem:
    texture_name: str
    foreign_texture_name: str
    container_path: str
    triage: str  # 'suspected_unknown_art' | 'reencode_noise' | 'filtered_ui_localization'
    spec_compatible: bool
    cn_spec: str
    foreign_spec: str
    metrics: VisualDiffMetrics | None = None
    preview_rel_path: str | None = None
    crop_rel_path: str | None = None
    reason: str = ""


@dataclass
class BundleDiscoveryReport:
    name: str
    known_family: str | None
    layer: str
    status: str  # 'cen_strong_signal' | 'suspected_unknown_art' | 'filtered_noise' | 'no_texture_diff'
    recommended_action: str  # 'rewrite_l2d_cen' | 'patch_textures' | 'reuse_foreign' | 'defer_spec_mismatch' | 'ignore'
    cn_has_cen: bool
    foreign_has_noncen: bool
    reverse_dep_count: int
    reverse_deps_sample: list[str] = field(default_factory=list)
    total_cn_textures: int = 0
    total_foreign_textures: int = 0
    diff_texture_count: int = 0
    cn_only_count: int = 0
    foreign_only_count: int = 0
    suspected_items: list[TextureDiscoveryItem] = field(default_factory=list)
    filtered_items: list[TextureDiscoveryItem] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def is_excluded_non_art_file(filename: str) -> bool:
    low = filename.lower()
    if not low.endswith(".unity3d"):
        return True
    if low in NON_ART_FILENAMES:
        return True
    if low.startswith(NON_ART_PREFIXES):
        return True
    return False


def is_ui_localization_noise(tex_name: str, container_path: str = "") -> bool:
    low_name = tex_name.lower()
    low_path = container_path.lower()
    return any(tok in low_name or tok in low_path for tok in UI_LOCALIZATION_SUBSTRINGS)


def parse_reverse_dependency_graph(root_manifest_bundle_bytes: bytes) -> dict[str, list[str]]:
    """
    Parse Unity's root `AssetBundleManifest` (`and.unity3d` / `win.unity3d` / `ios.unity3d`)
    and return `{bundle_filename: sorted(dependent_bundle_filenames)}`.
    """
    env = UnityPy.load(root_manifest_bundle_bytes)
    rev: dict[str, list[str]] = {}
    for obj in env.objects:
        if obj.type.name != "AssetBundleManifest":
            continue
        m = obj.read()
        names = {int(bid): str(bname) for bid, bname in getattr(m, "AssetBundleNames", [])}
        infos = {int(bid): info for bid, info in getattr(m, "AssetBundleInfos", [])}
        for bid, info in infos.items():
            src_name = names.get(bid, "")
            if not src_name:
                continue
            src_file = src_name if src_name.endswith(".unity3d") else f"{src_name}.unity3d"
            for dep_id in getattr(info, "AssetBundleDependencies", []):
                dep_name = names.get(int(dep_id), "")
                if not dep_name:
                    continue
                dep_file = dep_name if dep_name.endswith(".unity3d") else f"{dep_name}.unity3d"
                rev.setdefault(dep_file, []).append(src_file)
    for k in rev:
        rev[k] = sorted(set(rev[k]))
    return rev


def _container_path_by_pid(bundle_bytes: bytes) -> dict[int, str]:
    env = UnityPy.load(bundle_bytes)
    mapping: dict[int, str] = {}
    for obj in env.objects:
        if obj.type.name == "AssetBundle":
            ab = obj.read()
            for path, asset_info in getattr(ab, "m_Container", []):
                pid = int(asset_info.asset.path_id)
                mapping.setdefault(pid, str(path))
    return mapping


def pair_textures_accurate(
    cn_textures: list[TextureInfo],
    foreign_textures: list[TextureInfo],
    cn_paths_by_pid: dict[int, str],
    foreign_paths_by_pid: dict[int, str],
) -> tuple[list[tuple[TextureInfo, TextureInfo]], list[TextureInfo], list[TextureInfo]]:
    """
    Multi-pass texture pairing resilient to duplicate texture names inside UI/VFX bundles:
    1. Exact `(container_path, name)` 1:1 match.
    2. Exact `(name, raw_sha256)` multiset cancellation (eliminates identical multi-copy VFX textures).
    3. Exact `name` 1:1 match on remaining items.
    4. `sactx-*` canonical name 1:1 match on remaining items.
    """
    matched_cn: set[int] = set()
    matched_f: set[int] = set()
    pairs: list[tuple[TextureInfo, TextureInfo]] = []

    # Pass 1: unique (container_path, name)
    cn_by_cp: dict[tuple[str, str], list[TextureInfo]] = {}
    f_by_cp: dict[tuple[str, str], list[TextureInfo]] = {}
    for t in cn_textures:
        cp = cn_paths_by_pid.get(t.path_id, "")
        if cp:
            cn_by_cp.setdefault((cp, t.name), []).append(t)
    for t in foreign_textures:
        cp = foreign_paths_by_pid.get(t.path_id, "")
        if cp:
            f_by_cp.setdefault((cp, t.name), []).append(t)

    for key, c_list in cn_by_cp.items():
        f_list = f_by_cp.get(key, [])
        if len(c_list) == 1 and len(f_list) == 1:
            c, f = c_list[0], f_list[0]
            pairs.append((c, f))
            matched_cn.add(c.path_id)
            matched_f.add(f.path_id)

    # Pass 2: identical (name, raw_sha256) cancellation for multi-copy names
    f_by_name_sha: dict[tuple[str, str], list[TextureInfo]] = {}
    for t in foreign_textures:
        if t.path_id not in matched_f:
            f_by_name_sha.setdefault((t.name, t.raw_sha256), []).append(t)

    for c in cn_textures:
        if c.path_id in matched_cn:
            continue
        bucket = f_by_name_sha.get((c.name, c.raw_sha256))
        if bucket:
            f = bucket.pop()
            pairs.append((c, f))
            matched_cn.add(c.path_id)
            matched_f.add(f.path_id)

    # Pass 3: remaining exact name 1:1
    cn_rem_name: dict[str, list[TextureInfo]] = {}
    f_rem_name: dict[str, list[TextureInfo]] = {}
    for t in cn_textures:
        if t.path_id not in matched_cn:
            cn_rem_name.setdefault(t.name, []).append(t)
    for t in foreign_textures:
        if t.path_id not in matched_f:
            f_rem_name.setdefault(t.name, []).append(t)

    for name, c_list in cn_rem_name.items():
        f_list = f_rem_name.get(name, [])
        if len(c_list) == 1 and len(f_list) == 1:
            c, f = c_list[0], f_list[0]
            pairs.append((c, f))
            matched_cn.add(c.path_id)
            matched_f.add(f.path_id)

    # Pass 4: remaining sactx-* canonical name 1:1
    cn_rem_canon: dict[str, list[TextureInfo]] = {}
    f_rem_canon: dict[str, list[TextureInfo]] = {}
    for t in cn_textures:
        if t.path_id not in matched_cn:
            cn_rem_canon.setdefault(t.canonical_name, []).append(t)
    for t in foreign_textures:
        if t.path_id not in matched_f:
            f_rem_canon.setdefault(t.canonical_name, []).append(t)

    for cname, c_list in cn_rem_canon.items():
        f_list = f_rem_canon.get(cname, [])
        if len(c_list) == 1 and len(f_list) == 1:
            c, f = c_list[0], f_list[0]
            pairs.append((c, f))
            matched_cn.add(c.path_id)
            matched_f.add(f.path_id)

    cn_only = [t for t in cn_textures if t.path_id not in matched_cn]
    f_only = [t for t in foreign_textures if t.path_id not in matched_f]
    return pairs, cn_only, f_only


def _flatten_alpha_for_display(img: Image.Image, bg_rgb: tuple[int, int, int] = (32, 34, 40)) -> Image.Image:
    rgba = img.convert("RGBA")
    bg = Image.new("RGBA", rgba.size, (*bg_rgb, 255))
    return Image.alpha_composite(bg, rgba).convert("RGB")


def _zero_rgb_where_transparent(img: Image.Image) -> Image.Image:
    """Zero out hidden RGB garbage where alpha == 0 so invisible pixels never pollute diff metrics."""
    rgba = img.convert("RGBA")
    r, g, b, a = rgba.split()
    vis_mask = a.point(lambda v: 255 if v > 0 else 0, mode="L")
    zero = Image.new("L", rgba.size, 0)
    r = Image.composite(r, zero, vis_mask)
    g = Image.composite(g, zero, vis_mask)
    b = Image.composite(b, zero, vis_mask)
    return Image.merge("RGBA", (r, g, b, a))


def compute_visual_diff_metrics(
    cn_img: Image.Image,
    foreign_img: Image.Image,
    diff_threshold: int = BBOX_DIFF_THRESHOLD,
) -> tuple[VisualDiffMetrics, Image.Image]:
    """
    Compare decoded CN and Foreign RGBA images (ignoring hidden RGB noise where both pixels
    are fully transparent) and compute deterministic pixel metrics + visual difference heatmap.
    """
    cn_rgba = _zero_rgb_where_transparent(cn_img)
    f_rgba = _zero_rgb_where_transparent(foreign_img)
    cn_size = cn_rgba.size
    f_size = f_rgba.size
    resized = cn_size != f_size
    if resized:
        f_cmp = f_rgba.resize(cn_size, Image.Resampling.LANCZOS)
    else:
        f_cmp = f_rgba

    diff_rgba = ImageChops.difference(cn_rgba, f_cmp)
    r, g, b, a = diff_rgba.split()
    # Per-pixel max channel absolute difference (0..255)
    max_rg = ImageChops.lighter(r, g)
    max_ba = ImageChops.lighter(b, a)
    max_chan = ImageChops.lighter(max_rg, max_ba)

    hist = max_chan.histogram()  # 256 bins
    total_pixels = cn_size[0] * cn_size[1]
    if total_pixels == 0:
        metrics = VisualDiffMetrics(cn_size, f_size, resized, 0.0, 0, 99.0, 0.0, None, 0.0)
        return metrics, _flatten_alpha_for_display(cn_rgba)

    max_abs = 0
    for v in range(255, -1, -1):
        if hist[v] > 0:
            max_abs = v
            break

    sum_diff = sum(v * cnt for v, cnt in enumerate(hist))
    mean_abs = sum_diff / total_pixels
    changed_pixels = sum(hist[v] for v in range(diff_threshold + 1, 256))
    changed_ratio = changed_pixels / total_pixels

    # MSE across all 4 channels for PSNR
    ch_mse_sum = 0.0
    for ch in (r, g, b, a):
        ch_hist = ch.histogram()
        ch_mse_sum += sum((v * v) * cnt for v, cnt in enumerate(ch_hist))
    mse = ch_mse_sum / (total_pixels * 4.0)
    psnr = 99.0 if mse <= 1e-9 else 10.0 * math.log10((255.0 * 255.0) / mse)

    # Mask of significantly changed pixels -> bounding box
    mask = max_chan.point(lambda v: 255 if v > diff_threshold else 0, mode="L")
    bbox = mask.getbbox()
    if bbox is not None:
        bx0, by0, bx1, by1 = bbox
        bbox_area_ratio = ((bx1 - bx0) * (by1 - by0)) / total_pixels
    else:
        bbox_area_ratio = 0.0

    # Build red-highlighted heatmap overlaid on dimmed alpha-flattened CN image
    dim_cn = _flatten_alpha_for_display(cn_rgba).point(lambda v: int(v * 0.35))
    amp = max_chan.point(lambda v: min(255, v * 4) if v > diff_threshold else 0, mode="L")
    red_layer = Image.new("RGB", cn_size, (255, 48, 48))
    heatmap = Image.composite(red_layer, dim_cn, amp)
    if bbox is not None:
        draw = ImageDraw.Draw(heatmap)
        draw.rectangle(bbox, outline=(255, 230, 0), width=max(2, min(cn_size) // 200))

    metrics = VisualDiffMetrics(
        cn_size=cn_size,
        foreign_size=f_size,
        resized_for_compare=resized,
        mean_abs_diff=round(mean_abs, 3),
        max_abs_diff=max_abs,
        psnr_db=round(psnr, 2),
        changed_pixel_ratio=round(changed_ratio, 5),
        changed_bbox=bbox,
        bbox_area_ratio=round(bbox_area_ratio, 5),
    )
    return metrics, heatmap


def render_triage_previews(
    cn_img: Image.Image,
    foreign_img: Image.Image,
    heatmap: Image.Image,
    metrics: VisualDiffMetrics,
    out_triptych: Path,
    out_crop: Path | None = None,
    max_panel_dim: int = 768,
) -> tuple[bool, bool]:
    """Save 3-panel `[CN | INTL | Diff Heatmap]` PNG and optional zoomed bbox crop."""
    cn_rgb = _flatten_alpha_for_display(cn_img)
    f_rgb = _flatten_alpha_for_display(foreign_img)
    if f_rgb.size != cn_rgb.size:
        f_rgb = f_rgb.resize(cn_rgb.size, Image.Resampling.LANCZOS)

    w, h = cn_rgb.size
    scale = min(1.0, max_panel_dim / max(w, h, 1))
    pw, ph = max(1, int(w * scale)), max(1, int(h * scale))
    header_h = 26
    pad = 8

    p1 = cn_rgb.resize((pw, ph), Image.Resampling.LANCZOS) if scale < 1.0 else cn_rgb
    p2 = f_rgb.resize((pw, ph), Image.Resampling.LANCZOS) if scale < 1.0 else f_rgb
    p3 = heatmap.resize((pw, ph), Image.Resampling.LANCZOS) if scale < 1.0 else heatmap

    canvas = Image.new("RGB", (pw * 3 + pad * 4, ph + header_h + pad * 2), (24, 24, 28))
    draw = ImageDraw.Draw(canvas)
    canvas.paste(p1, (pad, header_h + pad))
    canvas.paste(p2, (pw + pad * 2, header_h + pad))
    canvas.paste(p3, (pw * 2 + pad * 3, header_h + pad))
    draw.text((pad, 6), f"CN ({metrics.cn_size[0]}x{metrics.cn_size[1]})", fill=(230, 230, 230))
    draw.text((pw + pad * 2, 6), f"INTL ({metrics.foreign_size[0]}x{metrics.foreign_size[1]})", fill=(230, 230, 230))
    draw.text(
        (pw * 2 + pad * 3, 6),
        f"DIFF px={metrics.changed_pixel_ratio*100:.2f}% PSNR={metrics.psnr_db}dB",
        fill=(255, 220, 100),
    )

    out_triptych.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_triptych)

    wrote_crop = False
    if out_crop is not None and metrics.changed_bbox is not None and metrics.bbox_area_ratio < 0.35:
        x0, y0, x1, y1 = metrics.changed_bbox
        margin = max(16, int(max(x1 - x0, y1 - y0) * 0.15))
        cx0 = max(0, x0 - margin)
        cy0 = max(0, y0 - margin)
        cx1 = min(w, x1 + margin)
        cy1 = min(h, y1 + margin)
        c1 = cn_rgb.crop((cx0, cy0, cx1, cy1))
        c2 = f_rgb.crop((cx0, cy0, cx1, cy1))
        cw, ch = c1.size
        cscale = min(1.0, max_panel_dim / max(cw, ch, 1))
        cpw, cph = max(1, int(cw * cscale)), max(1, int(ch * cscale))
        if cscale < 1.0:
            c1 = c1.resize((cpw, cph), Image.Resampling.LANCZOS)
            c2 = c2.resize((cpw, cph), Image.Resampling.LANCZOS)
        crop_canvas = Image.new("RGB", (cpw * 2 + pad * 3, cph + header_h + pad * 2), (24, 24, 28))
        cdraw = ImageDraw.Draw(crop_canvas)
        crop_canvas.paste(c1, (pad, header_h + pad))
        crop_canvas.paste(c2, (cpw + pad * 2, header_h + pad))
        cdraw.text((pad, 6), f"CN CROP [{cx0},{cy0},{cx1},{cy1}]", fill=(230, 230, 230))
        cdraw.text((cpw + pad * 2, 6), "INTL CROP", fill=(230, 230, 230))
        out_crop.parent.mkdir(parents=True, exist_ok=True)
        crop_canvas.save(out_crop)
        wrote_crop = True

    return True, wrote_crop


def _decode_textures_by_pid(bundle_bytes: bytes, target_pids: set[int]) -> dict[int, Image.Image]:
    if not target_pids:
        return {}
    env = UnityPy.load(bundle_bytes)
    out: dict[int, Image.Image] = {}
    for obj in env.objects:
        if obj.type.name == "Texture2D" and int(obj.path_id) in target_pids:
            d = obj.read()
            out[int(obj.path_id)] = d.image
    return out


def _safe_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name)[:120]


def _preview_stem(tex_name: str, container_path: str, path_id: int) -> str:
    if container_path:
        parts = [p for p in container_path.split("/") if p]
        if len(parts) >= 2:
            parent = parts[-2]
            if parent.lower() != tex_name.lower():
                return _safe_filename(f"{parent}__{tex_name}")
    return _safe_filename(f"{tex_name}_{path_id & 0xFFFF:04x}")


def probe_unknown_bundle(
    name: str,
    layer: str,
    cn_bytes: bytes,
    foreign_bytes: bytes,
    reverse_deps: list[str],
    triage_dir: Path | None,
    export_previews: bool = True,
) -> BundleDiscoveryReport:
    """Run all 4 deterministic discovery funnel stages on a single CN vs Foreign bundle pair."""
    known_family = classify_bundle_family(name)
    cn_paths = inspect_container_paths(cn_bytes)
    f_paths = inspect_container_paths(foreign_bytes)
    cn_has_cen = any("/cen/" in p for p in cn_paths)
    f_has_noncen = any("/noncen/" in p for p in f_paths)

    cn_tex, _ = inspect_textures(cn_bytes)
    f_tex, _ = inspect_textures(foreign_bytes)
    cn_cp = _container_path_by_pid(cn_bytes)
    f_cp_raw = _container_path_by_pid(foreign_bytes)
    f_cp = {pid: p.replace("/noncen/", "/cen/") for pid, p in f_cp_raw.items()}
    pairs, cn_only, f_only = pair_textures_accurate(cn_tex, f_tex, cn_cp, f_cp)
    diff_pairs = [(c, f) for c, f in pairs if c.raw_sha256 != f.raw_sha256]

    is_cen_l2d = cn_has_cen and f_has_noncen

    # Stage 1: zero texture diffs (unless strong /cen/ signal)
    if not is_cen_l2d and not diff_pairs and not f_only:
        return BundleDiscoveryReport(
            name=name,
            known_family=known_family,
            layer=layer,
            status="no_texture_diff",
            recommended_action="ignore",
            cn_has_cen=cn_has_cen,
            foreign_has_noncen=f_has_noncen,
            reverse_dep_count=len(reverse_deps),
            reverse_deps_sample=reverse_deps[:8],
            total_cn_textures=len(cn_tex),
            total_foreign_textures=len(f_tex),
            diff_texture_count=0,
            cn_only_count=len(cn_only),
            foreign_only_count=0,
            notes=["All matched textures are byte-identical (repack / prefab / script-only change)"],
        )

    # Stage 2: semantic UI/localization noise filter
    filtered_items: list[TextureDiscoveryItem] = []
    visual_candidates: list[tuple[TextureInfo, TextureInfo, str]] = []

    for c, f in diff_pairs:
        cpath = cn_cp.get(c.path_id, "")
        spec_eq = (c.width, c.height, c.texture_format, c.mip_count, c.raw_len) == (
            f.width,
            f.height,
            f.texture_format,
            f.mip_count,
            f.raw_len,
        )
        cn_spec = f"{c.width}x{c.height} fmt={c.texture_format} mips={c.mip_count} len={c.raw_len}"
        f_spec = f"{f.width}x{f.height} fmt={f.texture_format} mips={f.mip_count} len={f.raw_len}"
        if not is_cen_l2d and is_ui_localization_noise(c.name, cpath):
            filtered_items.append(
                TextureDiscoveryItem(
                    texture_name=c.name,
                    foreign_texture_name=f.name,
                    container_path=cpath,
                    triage="filtered_ui_localization",
                    spec_compatible=spec_eq,
                    cn_spec=cn_spec,
                    foreign_spec=f_spec,
                    reason="Matched deterministic UI/localization noise pattern",
                )
            )
        else:
            visual_candidates.append((c, f, cpath))

    # Stage 3: decode remaining visual candidates & compute pixel metrics + 3-panel heatmaps
    suspected_items: list[TextureDiscoveryItem] = []
    if visual_candidates:
        cn_imgs = _decode_textures_by_pid(cn_bytes, {c.path_id for c, _, _ in visual_candidates})
        f_imgs = _decode_textures_by_pid(foreign_bytes, {f.path_id for _, f, _ in visual_candidates})
        used_stems: set[str] = set()

        for c, f, cpath in visual_candidates:
            spec_eq = (c.width, c.height, c.texture_format, c.mip_count, c.raw_len) == (
                f.width,
                f.height,
                f.texture_format,
                f.mip_count,
                f.raw_len,
            )
            cn_spec = f"{c.width}x{c.height} fmt={c.texture_format} mips={c.mip_count} len={c.raw_len}"
            f_spec = f"{f.width}x{f.height} fmt={f.texture_format} mips={f.mip_count} len={f.raw_len}"
            c_img = cn_imgs.get(c.path_id)
            f_img = f_imgs.get(f.path_id)
            metrics = None
            preview_rel = None
            crop_rel = None

            if c_img is not None and f_img is not None:
                metrics, heatmap = compute_visual_diff_metrics(c_img, f_img)
                is_reencode_noise = (
                    not is_cen_l2d
                    and not metrics.resized_for_compare
                    and (metrics.changed_pixel_ratio < 0.0005 or (metrics.psnr_db > 45.0 and metrics.max_abs_diff <= 12))
                )
                if is_reencode_noise:
                    filtered_items.append(
                        TextureDiscoveryItem(
                            texture_name=c.name,
                            foreign_texture_name=f.name,
                            container_path=cpath,
                            triage="reencode_noise",
                            spec_compatible=spec_eq,
                            cn_spec=cn_spec,
                            foreign_spec=f_spec,
                            metrics=metrics,
                            reason=f"Imperceptible re-encode jitter (changed={metrics.changed_pixel_ratio*100:.4f}%, PSNR={metrics.psnr_db}dB)",
                        )
                    )
                    continue

                if export_previews and triage_dir is not None:
                    safe_b = _safe_filename(name)
                    stem = _preview_stem(c.name, cpath, c.path_id)
                    if stem in used_stems:
                        stem = f"{stem}_{c.path_id & 0xFFFF:04x}"
                    used_stems.add(stem)
                    triptych_path = triage_dir / safe_b / f"{stem}.diff.png"
                    crop_path = triage_dir / safe_b / f"{stem}.crop.png"
                    ok, wrote_crop = render_triage_previews(c_img, f_img, heatmap, metrics, triptych_path, crop_path)
                    if ok:
                        preview_rel = f"triage/{safe_b}/{stem}.diff.png"
                    if wrote_crop:
                        crop_rel = f"triage/{safe_b}/{stem}.crop.png"

            suspected_items.append(
                TextureDiscoveryItem(
                    texture_name=c.name,
                    foreign_texture_name=f.name,
                    container_path=cpath,
                    triage="cen_strong_signal" if is_cen_l2d else "suspected_unknown_art",
                    spec_compatible=spec_eq,
                    cn_spec=cn_spec,
                    foreign_spec=f_spec,
                    metrics=metrics,
                    preview_rel_path=preview_rel,
                    crop_rel_path=crop_rel,
                    reason=(
                        "Live2D /cen/ vs /noncen/ texture diff"
                        if is_cen_l2d
                        else "Real visual texture difference outside known UI/localization filters"
                    ),
                )
            )

    # Stage 4: dependency-based patch recommendation
    if is_cen_l2d:
        status = "cen_strong_signal"
        rec_action = "rewrite_l2d_cen"
    elif not suspected_items:
        status = "filtered_noise"
        rec_action = "ignore"
    else:
        status = "suspected_unknown_art"
        has_reverse_deps = len(reverse_deps) > 0
        has_mixed_filtered = len(filtered_items) > 0
        all_spec_compat = all(it.spec_compatible for it in suspected_items)
        if not has_reverse_deps and not has_mixed_filtered and layer == "IR" and cn_only == []:
            rec_action = "reuse_foreign"
        elif all_spec_compat:
            rec_action = "patch_textures"
        else:
            rec_action = "defer_spec_mismatch"

    notes: list[str] = []
    if is_cen_l2d:
        notes.append("CN container has /cen/ while Foreign has /noncen/: 100% confirmed censorship target")
    if len(reverse_deps) > 0 and suspected_items:
        notes.append(f"Referenced by {len(reverse_deps)} other bundle(s): whole-bundle reuse forbidden; must use patch_textures if approved")
    if f_only:
        notes.append(f"Foreign has {len(f_only)} unmatched texture(s): {[t.name for t in f_only[:5]]}")

    return BundleDiscoveryReport(
        name=name,
        known_family=known_family,
        layer=layer,
        status=status,
        recommended_action=rec_action,
        cn_has_cen=cn_has_cen,
        foreign_has_noncen=f_has_noncen,
        reverse_dep_count=len(reverse_deps),
        reverse_deps_sample=reverse_deps[:8],
        total_cn_textures=len(cn_tex),
        total_foreign_textures=len(f_tex),
        diff_texture_count=len(diff_pairs),
        cn_only_count=len(cn_only),
        foreign_only_count=len(f_only),
        suspected_items=suspected_items,
        filtered_items=filtered_items,
        notes=notes,
    )


def write_triage_gallery_html(
    out_dir: Path,
    platform: str,
    cn_res_ver: str,
    foreign_res_ver: str,
    reports: list[BundleDiscoveryReport],
) -> Path:
    """Write a self-contained static HTML gallery (`index.html`) for fast manual triage & policy export."""
    cards: list[dict[str, Any]] = []
    for r in reports:
        fam = r.known_family or "unknown"
        for it in r.suspected_items:
            if not it.preview_rel_path:
                continue
            m = it.metrics
            cards.append(
                {
                    "id": f"{r.name}::{it.texture_name}::{it.preview_rel_path}",
                    "bundle": r.name,
                    "family": fam,
                    "layer": r.layer,
                    "status": r.status,
                    "recommended": r.recommended_action,
                    "revDeps": r.reverse_dep_count,
                    "texture": it.texture_name,
                    "containerPath": it.container_path,
                    "specCompat": it.spec_compatible,
                    "cnSpec": it.cn_spec,
                    "foreignSpec": it.foreign_spec,
                    "changedPct": round(m.changed_pixel_ratio * 100, 2) if m else None,
                    "psnr": m.psnr_db if m else None,
                    "preview": it.preview_rel_path,
                    "crop": it.crop_rel_path,
                }
            )

    data_json = json.dumps(cards, ensure_ascii=False)
    html = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Stella Sora 美术差异三联图审阅 ({platform})</title>
<style>
  :root {{ --bg:#121318; --card:#1b1d24; --border:#2b2f3a; --text:#e8eaf0; --muted:#9aa0b2; --accent:#4f8cff; --ok:#2ecc71; --no:#e74c3c; --warn:#f39c12; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:system-ui,-apple-system,sans-serif; background:var(--bg); color:var(--text); }}
  header {{ position:sticky; top:0; z-index:10; background:rgba(18,19,24,.95); backdrop-filter:blur(8px); border-bottom:1px solid var(--border); padding:12px 18px; display:flex; flex-wrap:wrap; gap:10px; align-items:center; }}
  h1 {{ font-size:16px; margin:0 12px 0 0; }}
  .meta {{ font-size:12px; color:var(--muted); margin-right:auto; }}
  input, select, button {{ background:#232632; color:var(--text); border:1px solid var(--border); border-radius:6px; padding:6px 10px; font-size:13px; }}
  button {{ cursor:pointer; }}
  button:hover {{ border-color:var(--accent); }}
  button.primary {{ background:var(--accent); border-color:var(--accent); color:#fff; font-weight:600; }}
  .tabs {{ display:flex; flex-wrap:wrap; gap:6px; padding:10px 18px; border-bottom:1px solid var(--border); }}
  .tab {{ padding:5px 10px; border-radius:999px; font-size:12px; background:#1f222c; border:1px solid var(--border); cursor:pointer; }}
  .tab.active {{ background:var(--accent); border-color:var(--accent); color:#fff; }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fill, minmax(560px, 1fr)); gap:14px; padding:16px 18px 80px; }}
  .card {{ background:var(--card); border:1px solid var(--border); border-radius:10px; overflow:hidden; display:flex; flex-direction:column; }}
  .card.dec-allow {{ border-color:var(--ok); box-shadow:0 0 0 1px var(--ok) inset; }}
  .card.dec-exclude {{ border-color:var(--no); box-shadow:0 0 0 1px var(--no) inset; }}
  .card.dec-unsure {{ border-color:var(--warn); box-shadow:0 0 0 1px var(--warn) inset; }}
  .card-head {{ padding:10px 12px; border-bottom:1px solid var(--border); display:flex; flex-wrap:wrap; gap:6px; align-items:center; justify-content:space-between; font-size:12px; }}
  .title {{ font-weight:600; font-family:ui-monospace,monospace; word-break:break-all; }}
  .badges {{ display:flex; flex-wrap:wrap; gap:5px; }}
  .badge {{ padding:2px 6px; border-radius:4px; background:#262a36; color:var(--muted); font-size:11px; }}
  .badge.ok {{ background:rgba(46,204,113,.15); color:var(--ok); }}
  .badge.warn {{ background:rgba(243,156,18,.15); color:var(--warn); }}
  .badge.bad {{ background:rgba(231,76,60,.15); color:var(--no); }}
  .img-wrap {{ background:#111; padding:6px; cursor:zoom-in; }}
  .img-wrap img {{ width:100%; height:auto; display:block; border-radius:4px; }}
  .card-foot {{ padding:8px 12px; border-top:1px solid var(--border); display:flex; flex-wrap:wrap; gap:8px; align-items:center; justify-content:space-between; font-size:12px; color:var(--muted); }}
  .actions {{ display:flex; gap:6px; }}
  .actions button.active-allow {{ background:var(--ok); color:#0b1a10; border-color:var(--ok); font-weight:700; }}
  .actions button.active-exclude {{ background:var(--no); color:#fff; border-color:var(--no); font-weight:700; }}
  .actions button.active-unsure {{ background:var(--warn); color:#1a1204; border-color:var(--warn); font-weight:700; }}
  .lightbox {{ position:fixed; inset:0; background:rgba(0,0,0,.92); display:none; align-items:center; justify-content:center; z-index:100; padding:20px; cursor:zoom-out; }}
  .lightbox.open {{ display:flex; }}
  .lightbox img {{ max-width:96vw; max-height:94vh; border-radius:6px; }}
</style>
</head>
<body>
<header>
  <h1>美术差异三联图审阅 ({platform})</h1>
  <div class="meta">CN RES_VER={cn_res_ver} | INTL RES_VER={foreign_res_ver} | <span id="stats"></span></div>
  <input id="search" type="search" placeholder="搜索包名 / 纹理名..." />
  <select id="decFilter">
    <option value="all">全部审阅状态</option>
    <option value="pending">仅未审阅</option>
    <option value="allow">已标允许</option>
    <option value="exclude">已标保留国服</option>
    <option value="unsure">已标待定</option>
  </select>
  <button class="primary" id="exportBtn">导出 policy-decisions.json</button>
</header>
<div class="tabs" id="tabs"></div>
<div class="grid" id="grid"></div>
<div class="lightbox" id="lightbox"><img id="lightImg" alt="" /></div>
<script>
const CARDS = {data_json};
const STORE_KEY = "stella_triage_{platform}_{cn_res_ver}";
let decisions = {{}};
try {{ decisions = JSON.parse(localStorage.getItem(STORE_KEY) || "{{}}"); }} catch {{}}
let activeFamily = "all";

const famCounts = {{ all: CARDS.length }};
for (const c of CARDS) famCounts[c.family] = (famCounts[c.family] || 0) + 1;

function saveDecisions() {{ localStorage.setItem(STORE_KEY, JSON.stringify(decisions)); }}

function renderTabs() {{
  const tabs = document.getElementById("tabs");
  tabs.innerHTML = "";
  for (const fam of ["all", ...Object.keys(famCounts).filter(k => k !== "all").sort()]) {{
    const el = document.createElement("button");
    el.className = "tab" + (activeFamily === fam ? " active" : "");
    el.textContent = `${{fam}} (${{famCounts[fam]}})`;
    el.onclick = () => {{ activeFamily = fam; renderTabs(); renderGrid(); }};
    tabs.appendChild(el);
  }}
}}

function setDecision(id, val) {{
  if (decisions[id] === val) delete decisions[id];
  else decisions[id] = val;
  saveDecisions();
  renderGrid();
}}

function renderGrid() {{
  const q = document.getElementById("search").value.trim().toLowerCase();
  const df = document.getElementById("decFilter").value;
  const grid = document.getElementById("grid");
  grid.innerHTML = "";

  const allowN = Object.values(decisions).filter(v => v === "allow").length;
  const exclN = Object.values(decisions).filter(v => v === "exclude").length;
  const unsN = Object.values(decisions).filter(v => v === "unsure").length;

  const filtered = CARDS.filter(c => {{
    if (activeFamily !== "all" && c.family !== activeFamily) return false;
    const dec = decisions[c.id] || "pending";
    if (df !== "all" && dec !== df) return false;
    if (q && !(c.bundle.toLowerCase().includes(q) || c.texture.toLowerCase().includes(q) || (c.containerPath||"").toLowerCase().includes(q))) return false;
    return true;
  }});

  document.getElementById("stats").textContent =
    `显示 ${{filtered.length}} / ${{CARDS.length}} 张 | 允许:${{allowN}} 排除:${{exclN}} 待定:${{unsN}}`;

  for (const c of filtered) {{
    const dec = decisions[c.id] || "";
    const card = document.createElement("div");
    card.className = "card" + (dec ? ` dec-${{dec}}` : "");
    card.innerHTML = `
      <div class="card-head">
        <div class="title">${{c.bundle}} :: ${{c.texture}}</div>
        <div class="badges">
          <span class="badge">${{c.family}}</span>
          <span class="badge">${{c.layer}}</span>
          <span class="badge">revDeps=${{c.revDeps}}</span>
          <span class="badge ${{c.specCompat ? 'ok' : 'warn'}}">${{c.specCompat ? '规格兼容' : '规格不兼容'}}</span>
          <span class="badge">${{c.recommended}}</span>
        </div>
      </div>
      <div class="img-wrap">
        <img loading="lazy" src="${{c.preview}}" alt="${{c.texture}}" />
      </div>
      <div class="card-foot">
        <div>CN: ${{c.cnSpec}} | INTL: ${{c.foreignSpec}}${{c.crop ? ` | <a href="${{c.crop}}" target="_blank" style="color:#4f8cff">局部放大</a>` : ''}}</div>
        <div class="actions">
          <button class="${{dec==='allow'?'active-allow':''}}" data-act="allow">允许替换</button>
          <button class="${{dec==='exclude'?'active-exclude':''}}" data-act="exclude">保留国服</button>
          <button class="${{dec==='unsure'?'active-unsure':''}}" data-act="unsure">待定</button>
        </div>
      </div>`;
    card.querySelector(".img-wrap").onclick = () => {{
      document.getElementById("lightImg").src = c.preview;
      document.getElementById("lightbox").classList.add("open");
    }};
    for (const btn of card.querySelectorAll(".actions button")) {{
      btn.onclick = () => setDecision(c.id, btn.dataset.act);
    }}
    grid.appendChild(card);
  }}
}}

document.getElementById("search").oninput = renderGrid;
document.getElementById("decFilter").onchange = renderGrid;
document.getElementById("lightbox").onclick = () => document.getElementById("lightbox").classList.remove("open");
document.getElementById("exportBtn").onclick = () => {{
  const excludeTextures = {{}};
  const allowItems = [];
  const unsureItems = [];
  for (const c of CARDS) {{
    const d = decisions[c.id];
    if (d === "exclude") {{
      (excludeTextures[c.bundle] = excludeTextures[c.bundle] || []).push(c.texture);
    }} else if (d === "allow") {{
      allowItems.push({{ bundle: c.bundle, texture: c.texture, family: c.family, layer: c.layer, specCompat: c.specCompat }});
    }} else if (d === "unsure") {{
      unsureItems.push({{ bundle: c.bundle, texture: c.texture, family: c.family }});
    }}
  }}
  const blob = new Blob([JSON.stringify({{ exclude_textures: excludeTextures, allowed: allowItems, unsure: unsureItems }}, null, 2)], {{ type: "application/json" }});
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "policy-decisions.json";
  a.click();
}};

renderTabs();
renderGrid();
</script>
</body>
</html>
"""
    html_path = out_dir / "index.html"
    html_path.write_text(html, encoding="utf-8")
    return html_path


def run_discover(
    platform: str,
    out_dir: Path,
    cache_dir: Path,
    include_known: bool = False,
    art_only: bool = False,
    only_patterns: list[str] | None = None,
    workers: int = 4,
    export_previews: bool = True,
    log: Callable[[str], None] = print,
) -> dict[str, Path]:
    """
    Execute the deterministic 4-stage art discovery pipeline starting from CDN indices.
    Writes `discover-report.json`, `discover-report.md`, `index.html`, and `triage/**/*.diff.png`.
    """
    cdn = CdnClient(cache_dir=cache_dir)
    try:
        log(f"[1/4] Fetching CN ({platform}) & Foreign ({platform}) CDN indices, patch manifests, and root AssetBundleManifest...")
        cn_snap = cdn.fetch_snapshot("cn", platform)
        f_snap = cdn.fetch_snapshot("intl", platform)

        plat_code = PLATFORMS[platform][0]
        root_bundle_name = f"{plat_code}.unity3d"
        reverse_deps_map: dict[str, list[str]] = {}
        if root_bundle_name in cn_snap.assets:
            root_bytes = cdn.fetch_latest_asset(cn_snap, root_bundle_name)
            reverse_deps_map = parse_reverse_dependency_graph(root_bytes)
            log(f"      Parsed {root_bundle_name}: dependency graph covers {len(reverse_deps_map)} referenced bundles")

        candidates: list[tuple[str, str]] = []
        for name, cn_state in sorted(cn_snap.assets.items()):
            if is_excluded_non_art_file(name):
                continue
            f_state = f_snap.assets.get(name)
            if f_state is None or cn_state.latest_entry.md5 == f_state.latest_entry.md5:
                continue
            fam = classify_bundle_family(name)
            if art_only:
                if fam is None and name != "ui_big_sprites.unity3d":
                    continue
            elif not include_known and fam is not None:
                continue
            if only_patterns and not any(fnmatch.fnmatch(name, pat) for pat in only_patterns):
                continue
            candidates.append((name, cn_state.layer))

        scope_label = (
            "all art bundles (9 families + ui_big_sprites)"
            if art_only
            else ("all diff .unity3d" if include_known else "unknown (non-9-family) diff .unity3d")
        )
        log(f"[2/4] Found {len(candidates)} {scope_label} candidates to probe...")

        out_dir.mkdir(parents=True, exist_ok=True)
        triage_dir = (out_dir / "triage") if export_previews else None
        reports: list[BundleDiscoveryReport] = []

        download_items: list[tuple[str, str, IndexedFile]] = []
        layer_by_name = dict(candidates)
        cand_pending: dict[str, set[str]] = {}
        waiters: dict[str, list[str]] = {}
        for name, _layer in candidates:
            reqs = [
                *cdn.plan_asset_downloads(cn_snap, name),
                *cdn.plan_asset_downloads(f_snap, name),
            ]
            digests = {entry.checksum for _, _, entry in reqs if entry.checksum}
            cand_pending[name] = digests
            for d in digests:
                waiters.setdefault(d, []).append(name)
            download_items.extend(reqs)

        lock = threading.Lock()
        cond = threading.Condition(lock)
        dispatched: set[str] = set()
        active: set[Future] = set()
        done = 0
        total = len(candidates)
        first_error: BaseException | None = None
        prefetched: set[str] = set()

        def work(name: str, layer: str) -> BundleDiscoveryReport:
            cn_b, f_b = cdn.fetch_assets([(cn_snap, name), (f_snap, name)], prefetched_raw=prefetched)
            return probe_unknown_bundle(
                name=name,
                layer=layer,
                cn_bytes=cn_b,
                foreign_bytes=f_b,
                reverse_deps=reverse_deps_map.get(name, []),
                triage_dir=triage_dir,
                export_previews=export_previews,
            )

        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            def _on_done(name: str, fut: Future) -> None:
                nonlocal done, first_error
                try:
                    rep = fut.result()
                except BaseException as exc:
                    with lock:
                        active.discard(fut)
                        if first_error is None:
                            first_error = exc
                        cond.notify_all()
                    return
                with lock:
                    active.discard(fut)
                    done += 1
                    reports.append(rep)
                    log(
                        f"      [{done}/{total}] {rep.status:<22s} {rep.layer:2s} {rep.name:<40s} "
                        f"revDeps={rep.reverse_dep_count:<3d} suspect={len(rep.suspected_items)} "
                        f"filtered={len(rep.filtered_items)} -> {rep.recommended_action}"
                    )
                    if done == total and not active:
                        cond.notify_all()

            def _dispatch_locked(name: str) -> None:
                if first_error is not None or cand_pending[name] or name in dispatched:
                    return
                dispatched.add(name)
                fut = pool.submit(work, name, layer_by_name[name])
                active.add(fut)
                fut.add_done_callback(lambda f, n=name: _on_done(n, f))

            def _on_ready(digest: str) -> None:
                with lock:
                    if first_error is not None:
                        return
                    for name in waiters.get(digest, ()):
                        pending = cand_pending[name]
                        if digest in pending:
                            pending.discard(digest)
                            if not pending:
                                _dispatch_locked(name)

            def _on_err(digest: str, exc: Exception) -> None:
                nonlocal first_error
                with lock:
                    if first_error is None:
                        first_error = exc
                    cond.notify_all()

            handle = cdn.submit_raw_downloads(
                download_items,
                on_file_ready=_on_ready,
                on_file_error=_on_err,
                max_workers=max(4, workers * 2),
            )
            prefetched.update(handle.queued_digests)
            log(
                f"[3/4] Running 4-stage deterministic probe (workers={workers}, "
                f"queued_raw={len(handle.queued_digests)}, cached_raw={len(handle.already_ready)})..."
            )
            for d in handle.already_ready:
                _on_ready(d)
            with lock:
                for name, _layer in candidates:
                    _dispatch_locked(name)
                while first_error is None and (done < total or active):
                    cond.wait(timeout=0.5)
            if first_error is not None:
                handle.cancel()
                raise first_error
    finally:
        cdn.close()

    reports.sort(key=lambda r: (r.status != "cen_strong_signal", r.status != "suspected_unknown_art", r.name))

    by_status: dict[str, int] = {}
    total_suspected_tex = 0
    total_filtered_tex = 0
    for r in reports:
        by_status[r.status] = by_status.get(r.status, 0) + 1
        total_suspected_tex += len(r.suspected_items)
        total_filtered_tex += len(r.filtered_items)

    json_payload: dict[str, Any] = {
        "platform": platform,
        "includeKnown": include_known,
        "cn": {
            "gameVersion": cn_snap.latest_manifest.game_ver,
            "latestResVer": cn_snap.latest_manifest.res_ver,
        },
        "foreign": {
            "gameVersion": f_snap.latest_manifest.game_ver,
            "latestResVer": f_snap.latest_manifest.res_ver,
        },
        "summary": {
            "probedBundles": len(reports),
            "byStatus": by_status,
            "totalSuspectedTextures": total_suspected_tex,
            "totalFilteredTextures": total_filtered_tex,
        },
        "bundles": [asdict(r) for r in reports],
    }

    json_path = out_dir / "discover-report.json"
    json_path.write_text(json.dumps(json_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Clean Markdown summary report
    md_lines = [
        f"# Unknown Art Discovery Report ({platform})",
        "",
        f"- **CN**: `GAME_VER={cn_snap.latest_manifest.game_ver}`, `RES_VER={cn_snap.latest_manifest.res_ver}`",
        f"- **INTL**: `GAME_VER={f_snap.latest_manifest.game_ver}`, `RES_VER={f_snap.latest_manifest.res_ver}`",
        f"- **Probed bundles**: {len(reports)} | **Status breakdown**: `{by_status}`",
        f"- **Suspected textures requiring review**: **{total_suspected_tex}** (filtered UI/re-encode noise: {total_filtered_tex})",
        "",
        "## Actionable Findings (`cen_strong_signal` & `suspected_unknown_art`)",
        "",
        "| Bundle | Layer | Status | RevDeps | Suspected Textures | Recommended Action |",
        "|---|---|---|---:|---:|---|",
    ]
    actionable = [r for r in reports if r.status in ("cen_strong_signal", "suspected_unknown_art")]
    if not actionable:
        md_lines.append("| *(none)* | - | - | 0 | 0 | - |")
    else:
        for r in actionable:
            md_lines.append(
                f"| `{r.name}` | {r.layer} | `{r.status}` | {r.reverse_dep_count} | {len(r.suspected_items)} | `{r.recommended_action}` |"
            )
        md_lines.append("")
        md_lines.append("### Texture Details")
        md_lines.append("")
        for r in actionable:
            md_lines.append(f"#### `{r.name}` (`{r.layer}`, revDeps={r.reverse_dep_count}, recommended=`{r.recommended_action}`)")
            for note in r.notes:
                md_lines.append(f"- {note}")
            for it in r.suspected_items:
                m = it.metrics
                m_str = (
                    f"changed={m.changed_pixel_ratio*100:.2f}%, PSNR={m.psnr_db}dB, maxDiff={m.max_abs_diff}, bbox={m.changed_bbox}"
                    if m
                    else "no-metrics"
                )
                md_lines.append(
                    f"- **`{it.texture_name}`** (`spec_compat={it.spec_compatible}`): CN `{it.cn_spec}` vs INTL `{it.foreign_spec}` | {m_str}"
                )
                if it.preview_rel_path:
                    md_lines.append(f"  - Preview: `{it.preview_rel_path}`" + (f" | Crop: `{it.crop_rel_path}`" if it.crop_rel_path else ""))
            md_lines.append("")

    md_lines.extend(
        [
            "## Filtered / No-Diff Bundles",
            "",
            "| Bundle | Layer | Status | RevDeps | Filtered Textures | Note |",
            "|---|---|---|---:|---:|---|",
        ]
    )
    for r in reports:
        if r.status not in ("cen_strong_signal", "suspected_unknown_art"):
            note = r.notes[0] if r.notes else (f"filtered={len(r.filtered_items)}" if r.filtered_items else "")
            md_lines.append(
                f"| `{r.name}` | {r.layer} | `{r.status}` | {r.reverse_dep_count} | {len(r.filtered_items)} | {note} |"
            )

    md_path = out_dir / "discover-report.md"
    md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    html_path = write_triage_gallery_html(
        out_dir=out_dir,
        platform=platform,
        cn_res_ver=cn_snap.latest_manifest.res_ver,
        foreign_res_ver=f_snap.latest_manifest.res_ver,
        reports=reports,
    )

    log(
        f"[4/4] DONE! Probed {len(reports)} bundles -> {by_status}. "
        f"Suspected textures: {total_suspected_tex}. Gallery: {html_path}"
    )
    return {"json": json_path, "markdown": md_path, "html": html_path}
