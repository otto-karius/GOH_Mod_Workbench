//! Read-only archive metadata. Input order determines source precedence.
use pyo3::{
    exceptions::{PyOSError, PyValueError},
    prelude::*,
};
use rayon::prelude::*;
use std::{fs::File, io::BufReader, path::PathBuf};
use zip::ZipArchive;

use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc,
};

#[pyclass(frozen)]
#[derive(Clone, Default)]
struct CancelToken(Arc<AtomicBool>);
#[pymethods]
impl CancelToken {
    #[new]
    fn new() -> Self {
        Self::default()
    }
    fn cancel(&self) {
        self.0.store(true, Ordering::Release)
    }
    fn __call__(&self) -> bool {
        self.0.load(Ordering::Acquire)
    }
}
impl CancelToken {
    fn check(&self) -> PyResult<()> {
        if self.__call__() {
            return Err(pyo3::exceptions::PyInterruptedError::new_err("cancelled"));
        }
        Ok(())
    }
}
mod diff;
mod gem;
mod hash;
mod pages;
mod po;
type Member = (usize, String);

fn read_archive((source, path): (usize, &PathBuf)) -> Result<Vec<Member>, String> {
    let file = File::open(path).map_err(|e| format!("archive {source}: {e}"))?;
    let archive =
        ZipArchive::new(BufReader::new(file)).map_err(|e| format!("archive {source}: {e}"))?;
    let mut rows = Vec::with_capacity(archive.len());
    for i in 0..archive.len() {
        let item = archive
            .name_for_index(i)
            .ok_or_else(|| format!("archive {source}: missing entry {i}"))?;
        if !item.ends_with('/') {
            rows.push((source, item.to_owned()));
        }
    }
    Ok(rows)
}

#[pyclass]
struct ArchiveBatch {
    rows: std::vec::IntoIter<Member>,
}
#[pymethods]
impl ArchiveBatch {
    fn take(&mut self, py: Python<'_>, count: usize) -> PyResult<Vec<Member>> {
        if count == 0 {
            return Err(PyValueError::new_err("positive batch size required"));
        }
        Ok(py.allow_threads(|| self.rows.by_ref().take(count).collect()))
    }
    fn __len__(&self) -> usize {
        self.rows.len()
    }
}

#[pyfunction]
fn scan_archive_names(py: Python<'_>, paths: Vec<PathBuf>) -> PyResult<ArchiveBatch> {
    py.allow_threads(move || {
        let batches: Result<Vec<_>, _> = paths.par_iter().enumerate().map(read_archive).collect();
        let rows = batches
            .map_err(PyOSError::new_err)?
            .into_iter()
            .flatten()
            .collect::<Vec<_>>();
        Ok(ArchiveBatch {
            rows: rows.into_iter(),
        })
    })
}

#[pymodule]
fn goh_mm_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(pages::vanilla_pages, m)?)?;
    m.add_function(wrap_pyfunction!(gem::parse_gem_dual_syntax, m)?)?;
    m.add_function(wrap_pyfunction!(gem::parse_gem_batch, m)?)?;
    m.add_function(wrap_pyfunction!(hash::sha256_batch, m)?)?;
    m.add_class::<ArchiveBatch>()?;
    m.add_function(wrap_pyfunction!(diff::diff_three_way, m)?)?;
    m.add_function(wrap_pyfunction!(po::po_keys, m)?)?;
    m.add_class::<CancelToken>()?;
    m.add_function(wrap_pyfunction!(scan_archive_names, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn missing_archive_returns_source_number() {
        let missing = PathBuf::from("missing-fixture.pak");
        assert!(read_archive((17, &missing))
            .unwrap_err()
            .starts_with("archive 17:"));
    }
}
