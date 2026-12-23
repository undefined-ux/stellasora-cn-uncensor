use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use std::{
    fs,
    path::{Path, PathBuf},
    sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    },
};
use tempfile::NamedTempFile;

pub const DEFAULT_WORKERS: usize = 4;
pub const MAX_WORKERS: usize = 32;

#[derive(Serialize, Deserialize)]
struct Settings {
    concurrency: usize,
}

pub fn data_dir() -> Result<PathBuf> {
    let base = std::env::var_os("LOCALAPPDATA").context("找不到本地应用数据目录")?;
    let base = PathBuf::from(base);
    ensure!(base.is_absolute(), "本地应用数据目录不是绝对路径");
    Ok(base.join("StellaHelper"))
}

fn path() -> Result<PathBuf> {
    Ok(data_dir()?.join("settings.json"))
}

fn load_from(path: &Path) -> usize {
    fs::read(path)
        .ok()
        .and_then(|raw| serde_json::from_slice::<Settings>(&raw).ok())
        .map(|s| s.concurrency)
        .filter(|n| (1..=MAX_WORKERS).contains(n))
        .unwrap_or(DEFAULT_WORKERS)
}

fn save_to(path: &Path, concurrency: usize) -> Result<()> {
    ensure!(
        (1..=MAX_WORKERS).contains(&concurrency),
        "下载并发数超出范围"
    );
    let dir = path.parent().context("无效的设置目录")?;
    fs::create_dir_all(dir)?;
    let mut tmp = NamedTempFile::new_in(dir)?;
    serde_json::to_writer(&mut tmp, &Settings { concurrency })?;
    tmp.persist(path)?;
    Ok(())
}

// The active job and UI share only the requested limit. Server throttling
// belongs to the individual download and is never written to settings.
#[derive(Clone)]
pub struct Concurrency(Arc<AtomicUsize>);

impl Default for Concurrency {
    fn default() -> Self {
        Self(Arc::new(AtomicUsize::new(DEFAULT_WORKERS)))
    }
}

impl Concurrency {
    pub fn load() -> Self {
        let value = Self::default();
        if let Ok(path) = path() {
            value.set(load_from(&path));
        }
        value
    }

    pub fn get(&self) -> usize {
        self.0.load(Ordering::Relaxed)
    }
    pub fn set(&self, n: usize) {
        self.0.store(n.clamp(1, MAX_WORKERS), Ordering::Relaxed);
    }
    pub fn save(&self) -> Result<()> {
        save_to(&path()?, self.get())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn defaults_and_round_trips() -> Result<()> {
        let tmp = tempfile::tempdir()?;
        let path = tmp.path().join("StellaHelper/settings.json");
        assert_eq!(load_from(&path), 4);
        for n in [1, 32, 9, 4] {
            save_to(&path, n)?;
            assert_eq!(load_from(&path), n);
        }
        for bad in ["invalid", r#"{"concurrency":0}"#, r#"{"concurrency":33}"#] {
            fs::write(&path, bad)?;
            assert_eq!(load_from(&path), 4);
        }
        Ok(())
    }
}
