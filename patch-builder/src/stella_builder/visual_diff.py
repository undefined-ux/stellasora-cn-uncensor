"""Decoded RGBA texture pixel-diff metrics and re-encode noise classification."""
from __future__ import annotations

from dataclasses import dataclass
import math

from PIL import Image, ImageChops, ImageDraw

try:
    import stella_bsmerge
except ModuleNotFoundError as exc:
    if exc.name != "stella_bsmerge":
        raise
    stella_bsmerge = None

# Older wheels only expose BSDIFF. Never hide errors from an installed scanner.
_native_stats = getattr(stella_bsmerge, "rgba_diff_stats", None)

BBOX_DIFF_THRESHOLD = 8
DEFAULT_NOISE_MAX_CHANGED_RATIO = 0.0005
DEFAULT_NOISE_MIN_PSNR_DB = 45.0
DEFAULT_NOISE_MAX_ABS_DIFF = 12
TILE_SIZE = 8
MIN_STRONG_PIXELS_PER_TILE = 16
BBox = tuple[int, int, int, int]


@dataclass(frozen=True)
class VisualDiffMetrics:
    cn_size: tuple[int, int]
    foreign_size: tuple[int, int]
    resized_for_compare: bool
    mean_abs_diff: float
    max_abs_diff: int
    psnr_db: float
    changed_pixel_ratio: float
    changed_bbox: BBox | None  # exclusive upper bounds
    bbox_area_ratio: float
    max_strong_pixels_per_tile: int = 0


def _rgba(img: Image.Image) -> Image.Image:
    return img if img.mode == "RGBA" else img.convert("RGBA")


def _flatten_alpha_for_display(img: Image.Image, bg_rgb: tuple[int, int, int] = (32, 34, 40)) -> Image.Image:
    bg = Image.new("RGBA", img.size, (*bg_rgb, 255))
    return Image.alpha_composite(bg, _rgba(img)).convert("RGB")


def _pixel_diff(a: Image.Image, b: Image.Image) -> tuple[Image.Image, Image.Image]:
    # RGBa is Pillow's premultiplied mode. Alpha itself still contributes to error.
    diff = ImageChops.difference(a.convert("RGBa"), b.convert("RGBa"))
    r, g, b_channel, alpha = diff.split()
    return diff, ImageChops.lighter(ImageChops.lighter(r, g), ImageChops.lighter(b_channel, alpha))


def _max_tile_count(delta: Image.Image, strong: int) -> int:
    # Box averaging a mask of 0 or 64 over exactly 64 pixels yields integer counts.
    # Pad partial edge tiles so the denominator stays fixed.
    mask = delta.point(lambda v: TILE_SIZE**2 if v > strong else 0)
    w, h = mask.size
    if w % TILE_SIZE or h % TILE_SIZE:
        mask = mask.crop((0, 0, w + (-w % TILE_SIZE), h + (-h % TILE_SIZE)))
    return mask.reduce(TILE_SIZE).getextrema()[1]


def _pillow_stats(
    diff: Image.Image, delta: Image.Image, threshold: int, strong: int
) -> tuple[int, int, int, int, BBox | None, int]:
    squared = sum((v % 256) ** 2 * count for v, count in enumerate(diff.histogram()))
    hist = delta.histogram()
    total = sum(v * count for v, count in enumerate(hist))
    peak = max(v for v, count in enumerate(hist) if count)
    changed = sum(hist[threshold + 1:])
    bbox = delta.point(lambda v: 255 if v > threshold else 0).getbbox() if changed else None
    densest = _max_tile_count(delta, strong) if peak > strong else 0
    return squared, changed, total, peak, bbox, densest


def build_diff_heatmap(
    cn_img: Image.Image,
    foreign_img: Image.Image,
    metrics: VisualDiffMetrics,
    diff_threshold: int = BBOX_DIFF_THRESHOLD,
    *,
    delta: Image.Image | None = None,
) -> Image.Image:
    """Render only when exporting a preview, reusing Pillow's delta if available."""
    if delta is None:
        other = _rgba(foreign_img)
        if metrics.resized_for_compare:
            other = other.resize(cn_img.size, Image.Resampling.LANCZOS)
        _, delta = _pixel_diff(_rgba(cn_img), other)
    dim_cn = _flatten_alpha_for_display(cn_img).point(lambda v: int(v * 0.35))
    amp = delta.point(lambda v: min(255, v * 4) if v > diff_threshold else 0)
    heatmap = Image.composite(Image.new("RGB", cn_img.size, (255, 48, 48)), dim_cn, amp)
    if metrics.changed_bbox is not None:
        x0, y0, x1, y1 = metrics.changed_bbox
        ImageDraw.Draw(heatmap).rectangle(
            (x0, y0, x1 - 1, y1 - 1), outline=(255, 230, 0), width=max(2, min(cn_img.size) // 200)
        )
    return heatmap


def compute_visual_diff_metrics(
    cn_img: Image.Image,
    foreign_img: Image.Image,
    diff_threshold: int = BBOX_DIFF_THRESHOLD,
    *,
    build_heatmap: bool = True,
    strong_threshold: int = DEFAULT_NOISE_MAX_ABS_DIFF,
) -> tuple[VisualDiffMetrics, Image.Image | None]:
    """Compare premultiplied RGBA pixels. Keep full precision until display."""
    if not 0 <= diff_threshold <= 255 or not 0 <= strong_threshold <= 255:
        raise ValueError("pixel thresholds must be in [0, 255]")
    size, f_size = cn_img.size, foreign_img.size
    resized = size != f_size
    n = size[0] * size[1]
    if not n or 0 in f_size:
        metrics = VisualDiffMetrics(size, f_size, resized, 0.0, 0, 99.0, 0.0, None, 0.0)
        return metrics, (_flatten_alpha_for_display(cn_img) if build_heatmap else None)

    a, b = _rgba(cn_img), _rgba(foreign_img)
    if resized:
        b = b.resize(size, Image.Resampling.LANCZOS)
    delta = None
    if _native_stats is not None and not build_heatmap:
        stats = _native_stats(a.tobytes(), b.tobytes(), size[0], diff_threshold, strong_threshold)
    else:
        diff, delta = _pixel_diff(a, b)
        stats = _pillow_stats(diff, delta, diff_threshold, strong_threshold)
    squared, changed, total, peak, bbox, densest = stats
    psnr = 99.0 if squared == 0 else 10 * math.log10(255**2 * 4 * n / squared)
    area = (bbox[2] - bbox[0]) * (bbox[3] - bbox[1]) if bbox else 0
    metrics = VisualDiffMetrics(
        size, f_size, resized, total / n, peak, psnr, changed / n, bbox, area / n, densest
    )
    heatmap = build_diff_heatmap(a, b, metrics, diff_threshold, delta=delta) if build_heatmap else None
    return metrics, heatmap


def is_reencode_noise(
    metrics: VisualDiffMetrics,
    *,
    max_changed_ratio: float = DEFAULT_NOISE_MAX_CHANGED_RATIO,
    min_psnr_db: float = DEFAULT_NOISE_MIN_PSNR_DB,
    max_abs_diff: int = DEFAULT_NOISE_MAX_ABS_DIFF,
) -> bool:
    """Protect dense local edits even when a large atlas dilutes their global error."""
    if metrics.resized_for_compare or metrics.max_strong_pixels_per_tile >= MIN_STRONG_PIXELS_PER_TILE:
        return False
    return metrics.psnr_db > min_psnr_db and (
        metrics.changed_pixel_ratio < max_changed_ratio or metrics.max_abs_diff <= max_abs_diff
    )
