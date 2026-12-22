//! Compare straight RGBA8 input in premultiplied space, retaining the alpha channel.
use pyo3::{exceptions::PyValueError, prelude::*};

const TILE: usize = 8;
type Bbox = (usize, usize, usize, usize);
type Stats = (u64, u64, u64, u8, Option<Bbox>, u8);

#[inline]
fn premultiply(value: u8, alpha: u8) -> u8 {
    ((u16::from(value) * u16::from(alpha) + 127) / 255) as u8
}

fn scan(a: &[u8], b: &[u8], width: usize, threshold: u8, strong: u8) -> Stats {
    let (pixels_a, _) = a.as_chunks::<4>();
    let (pixels_b, _) = b.as_chunks::<4>();
    let (mut squared, mut changed, mut total, mut peak) = (0u64, 0u64, 0u64, 0u8);
    let (mut left, mut top, mut right, mut bottom) = (width, pixels_a.len() / width, 0, 0);
    // Keep only the current eight rows of tile counts.
    let mut tiles = vec![0u8; width.div_ceil(TILE)];
    let mut densest = 0;
    for (y, (row_a, row_b)) in pixels_a
        .chunks_exact(width)
        .zip(pixels_b.chunks_exact(width))
        .enumerate()
    {
        if y % TILE == 0 {
            tiles.fill(0);
        }
        for (x, (p, q)) in row_a.iter().zip(row_b).enumerate() {
            if p == q {
                continue;
            }
            let mut delta = p[3].abs_diff(q[3]);
            let mut sum = u32::from(delta).pow(2);
            for c in 0..3 {
                let d = premultiply(p[c], p[3]).abs_diff(premultiply(q[c], q[3]));
                sum += u32::from(d).pow(2);
                delta = delta.max(d);
            }
            squared += u64::from(sum);
            total += u64::from(delta);
            peak = peak.max(delta);
            if delta > threshold {
                changed += 1;
                left = left.min(x);
                top = top.min(y);
                right = right.max(x + 1);
                bottom = y + 1;
            }
            if delta > strong {
                let count = &mut tiles[x / TILE];
                *count += 1;
                densest = densest.max(*count);
            }
        }
    }
    let bbox = (changed > 0).then_some((left, top, right, bottom));
    (squared, changed, total, peak, bbox, densest)
}

/// Return squared error, changed count, sum and peak of pixel maxima, bbox and max strong pixels per 8x8 tile.
#[pyfunction]
pub fn rgba_diff_stats(
    py: Python<'_>,
    a: &[u8],
    b: &[u8],
    width: usize,
    threshold: u8,
    strong: u8,
) -> PyResult<Stats> {
    if width == 0 || width > a.len() / 4 || a.len() != b.len() || !a.len().is_multiple_of(width * 4)
    {
        return Err(PyValueError::new_err(
            "expected equally sized, complete nonempty RGBA rows",
        ));
    }
    Ok(py.detach(|| scan(a, b, width, threshold, strong)))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn alpha_and_tile_boundaries() {
        let a = [255, 255, 255, 0].repeat(81);
        let mut b = [255, 255, 255, 1].repeat(81);
        assert_eq!(scan(&a, &b, 9, 8, 12), (324, 0, 81, 1, None, 0));
        for i in [70, 71, 79, 80] {
            b[4 * i + 3] = 255;
        }
        assert_eq!(
            scan(&a, &b, 9, 8, 12),
            (
                4 * (77 + 4 * 255 * 255),
                4,
                77 + 4 * 255,
                255,
                Some((7, 7, 9, 9)),
                1
            )
        );
    }
}
