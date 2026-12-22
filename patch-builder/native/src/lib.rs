//! Native BSDIFF40 reconstruction and texture comparison.
mod visual_diff;
use bzip2::read::BzDecoder;
use md5::{Digest, Md5};
use pyo3::{exceptions::PyValueError, prelude::*, types::PyBytes};
use rayon::{join, prelude::*, ThreadPool, ThreadPoolBuilder};
use std::{
    fs,
    io::{self, Read},
};

const MAX_BLOCK: usize = 512 * 1024 * 1024;

fn invalid(msg: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, msg)
}

// BSDIFF40 uses little-endian sign-magnitude, not two's complement.
fn number(bytes: &[u8]) -> i64 {
    let v = u64::from_le_bytes(bytes[..8].try_into().unwrap());
    let magnitude = (v & i64::MAX as u64) as i64;
    if v >> 63 == 1 {
        -magnitude
    } else {
        magnitude
    }
}

fn length(bytes: &[u8]) -> io::Result<usize> {
    usize::try_from(number(bytes)).map_err(|_| invalid("invalid BSDIFF length"))
}

fn inflate(src: &[u8], limit: usize) -> io::Result<Vec<u8>> {
    let mut data = Vec::new();
    BzDecoder::new(src)
        .take(limit as u64 + 1)
        .read_to_end(&mut data)?;
    if data.len() > limit {
        return Err(invalid("oversized BSDIFF block"));
    }
    Ok(data)
}

fn take<'a>(src: &mut &'a [u8], n: usize) -> io::Result<&'a [u8]> {
    let (head, tail) = src
        .split_at_checked(n)
        .ok_or_else(|| invalid("truncated BSDIFF block"))?;
    *src = tail;
    Ok(head)
}

fn apply(old: &[u8], patch: &[u8]) -> io::Result<Vec<u8>> {
    if patch.len() < 32 || &patch[..8] != b"BSDIFF40" {
        return Err(invalid("invalid BSDIFF40 header"));
    }
    let size = length(&patch[24..])?;
    if size > MAX_BLOCK {
        return Err(invalid("oversized BSDIFF output"));
    }
    let mut rest = &patch[32..];
    let ctrl = take(&mut rest, length(&patch[8..])?)?;
    let diffs = take(&mut rest, length(&patch[16..])?)?;
    // Independent BZip2 streams; only the final application of control tuples is ordered.
    let (ctrl, (diffs, extra)) = join(
        || inflate(ctrl, MAX_BLOCK),
        || join(|| inflate(diffs, size), || inflate(rest, size)),
    );
    let (ctrl, diffs, extra) = (ctrl?, diffs?, extra?);
    let (mut ctrl, mut diffs, mut extra) = (&ctrl[..], &diffs[..], &extra[..]);
    let mut out = Vec::with_capacity(size);
    let mut pos = 0_i64;
    while out.len() < size {
        let triple = take(&mut ctrl, 24)?;
        let add = length(triple)?;
        let copy = length(&triple[8..])?;
        let seek = number(&triple[16..]);
        if add > size - out.len() || copy > size - out.len() - add {
            return Err(invalid("BSDIFF control exceeds output size"));
        }
        let delta = take(&mut diffs, add)?;
        let next = pos
            .checked_add(add as i64)
            .ok_or_else(|| invalid("BSDIFF position overflow"))?;
        // Outside the base file the spec defines the old byte as zero.
        let first = pos.clamp(0, old.len() as i64) as usize;
        let last = next.clamp(0, old.len() as i64) as usize;
        let offset = out.len();
        out.extend_from_slice(delta);
        if first < last {
            let start = offset + (first as i64 - pos) as usize;
            for (dst, src) in out[start..].iter_mut().zip(&old[first..last]) {
                *dst = dst.wrapping_add(*src);
            }
        }
        out.extend_from_slice(take(&mut extra, copy)?);
        pos = next
            .checked_add(seek)
            .ok_or_else(|| invalid("BSDIFF seek overflow"))?;
    }
    Ok(out)
}

fn read_file(path: &str) -> io::Result<Vec<u8>> {
    let mut data = Vec::new();
    fs::File::open(path)?
        .take(MAX_BLOCK as u64 + 1)
        .read_to_end(&mut data)?;
    if data.len() > MAX_BLOCK {
        return Err(invalid("oversized input file"));
    }
    Ok(data)
}

fn chain(paths: &[String], checks: &[String]) -> io::Result<Vec<u8>> {
    let mut data = read_file(&paths[0])?;
    for (i, file) in paths[1..].iter().enumerate() {
        data = apply(&data, &read_file(file)?)
            .map_err(|e| invalid(&format!("patch {}: {e}", i + 1)))?;
        if let Some(expected) = checks.get(i).filter(|s| !s.is_empty()) {
            if !format!("{:x}", Md5::digest(&data)).eq_ignore_ascii_case(expected) {
                return Err(invalid(&format!("patch {}: target MD5 mismatch", i + 1)));
            }
        }
    }
    Ok(data)
}

/// A reusable pool. Concurrent Python callers share the same thread budget.
#[pyclass]
struct Merger {
    pool: ThreadPool,
}

#[pymethods]
impl Merger {
    #[new]
    fn new(threads: u64) -> PyResult<Self> {
        if !(1..=256).contains(&threads) {
            return Err(PyValueError::new_err("threads must be in 1..=256"));
        }
        let pool = ThreadPoolBuilder::new()
            .num_threads(threads as usize)
            .build()
            .map_err(|e| PyValueError::new_err(e.to_string()))?;
        Ok(Self { pool })
    }

    /// path = [base, patch1, patch2, ...], with optional per-step target MD5s.
    #[pyo3(signature = (path, checksums=None))]
    fn merge<'py>(
        &self,
        py: Python<'py>,
        path: Vec<String>,
        checksums: Option<Vec<String>>,
    ) -> PyResult<Bound<'py, PyBytes>> {
        if path.len() < 2 {
            return Err(PyValueError::new_err(
                "expected a base and at least one patch",
            ));
        }
        if checksums
            .as_ref()
            .is_some_and(|v| v.len() != path.len() - 1)
        {
            return Err(PyValueError::new_err("expected one checksum per patch"));
        }
        let checks = checksums.unwrap_or_default();
        let data = py.detach(|| self.pool.install(|| chain(&path, &checks)))?;
        Ok(PyBytes::new(py, &data))
    }

    /// Schedule independent chains on the shared pool, returning results in input order.
    #[pyo3(signature = (paths, checksums=None))]
    fn merge_many<'py>(
        &self,
        py: Python<'py>,
        paths: Vec<Vec<String>>,
        checksums: Option<Vec<Vec<String>>>,
    ) -> PyResult<Vec<Bound<'py, PyBytes>>> {
        if paths.iter().any(|path| path.len() < 2) {
            return Err(PyValueError::new_err(
                "each job needs a base and at least one patch",
            ));
        }
        if checksums.as_ref().is_some_and(|checks| {
            checks.len() != paths.len()
                || paths
                    .iter()
                    .zip(checks)
                    .any(|(path, sums)| sums.len() != path.len() - 1)
        }) {
            return Err(PyValueError::new_err(
                "expected one checksum per patch in each job",
            ));
        }
        let results = py.detach(|| {
            self.pool.install(|| {
                paths
                    .par_iter()
                    .enumerate()
                    .with_max_len(1)
                    .map(|(index, path)| {
                        let sums = checksums.as_ref().map_or(&[][..], |all| &all[index][..]);
                        chain(path, sums)
                            .map_err(|e| io::Error::new(e.kind(), format!("job {index}: {e}")))
                    })
                    .collect::<io::Result<Vec<_>>>()
            })
        })?;
        Ok(results
            .into_iter()
            .map(|data| PyBytes::new(py, &data))
            .collect())
    }
}

/// Apply an ordered chain of BSDIFF40 files and return the final bytes.
#[pyfunction]
fn merge(py: Python<'_>, path: Vec<String>, threads: u64) -> PyResult<Bound<'_, PyBytes>> {
    Merger::new(threads)?.merge(py, path, None)
}

#[pymodule]
fn stella_bsmerge(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Merger>()?;
    m.add_function(wrap_pyfunction!(visual_diff::rgba_diff_stats, m)?)?;
    m.add_function(wrap_pyfunction!(merge, m)?)?;
    Ok(())
}
