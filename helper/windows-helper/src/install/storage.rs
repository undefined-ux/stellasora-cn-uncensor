use super::*;
use sha2::Sha256;
use std::os::windows::ffi::OsStrExt;

const LEGACY: &str = ".stella-helper";

fn partial(name: &str) -> bool {
    name.strip_prefix(".tmp")
        .is_some_and(|s| s.len() == 6 && s.bytes().all(|c| c.is_ascii_alphanumeric()))
}

fn remove_partials(dir: &Path) -> Result<()> {
    for entry in fs::read_dir(dir)? {
        let entry = entry?;
        if entry.file_type()?.is_file() && entry.file_name().to_str().is_some_and(partial) {
            reject_link(&entry.path())?;
            fs::remove_file(entry.path())?;
        }
    }
    Ok(())
}

fn lock(path: &Path, create: bool) -> Result<File> {
    reject_link(path)?;
    let file = File::options()
        .create(create)
        .truncate(false)
        .write(true)
        .open(path)?;
    file.try_lock().context("已有助手正在操作该游戏目录")?;
    Ok(file)
}

impl<'a> Installer<'a> {
    pub fn open(root: &'a Path) -> Result<Self> {
        Self::open_in(root, &crate::settings::data_dir()?)
    }

    pub(crate) fn open_in(root: &'a Path, base: &Path) -> Result<Self> {
        ensure!(root.join(EXE).is_file(), "当前目录中未找到 xtlr.exe");
        for path in ["Patch_Store", BUNDLES, CONFIG, INDEX, LEGACY] {
            reject_link(&root.join(path))?;
        }
        // Resolve folder aliases before choosing the per-installation data
        // directory. Hash the native path to avoid lossy Unicode conversions.
        let canonical = root.canonicalize()?;
        let bytes: Vec<_> = canonical
            .as_os_str()
            .encode_wide()
            .flat_map(u16::to_le_bytes)
            .collect();
        let key = format!("{:x}", Sha256::digest(bytes));
        let games = base.join("games");
        let state = games.join(key);
        let cache = state.join("cache");
        let backups = state.join("backups");
        let ancestor = base
            .ancestors()
            .find(|p| p.exists())
            .context("无法定位助手数据目录")?;
        ensure!(
            !ancestor.canonicalize()?.starts_with(&canonical),
            "助手数据目录不能位于游戏目录中"
        );
        for dir in [base, &games, &state, &cache, &backups] {
            reject_link(dir)?;
            fs::create_dir_all(dir)
                .with_context(|| format!("无法创建助手数据目录 · {}", dir.display()))?;
        }
        for name in [JOURNAL, INSTALLED] {
            reject_link(&state.join(name))?;
        }
        let _lock = lock(&state.join("lock"), true)?;
        let installer = Self {
            root,
            state,
            cache,
            backups,
            _lock,
        };
        for dir in [&installer.state, &installer.cache, &installer.backups] {
            remove_partials(dir).context("无法清理中断留下的临时文件")?;
        }
        installer.migrate().context("无法迁移旧版助手数据")?;
        Ok(installer)
    }

    pub fn pending(&self) -> Result<bool> {
        Ok(self.state.join(JOURNAL).try_exists()?)
    }

    pub fn installed(&self) -> Result<Option<String>> {
        read_optional(&self.state.join(INSTALLED))?
            .map(|data| {
                serde_json::from_slice::<Installed>(&data)
                    .map(|record| record.release)
                    .context("安装记录损坏")
            })
            .transpose()
    }

    // Copy first, verify, then retire only known legacy files. A retry after
    // interruption can reuse matching copies, including on another volume.
    fn migrate(&self) -> Result<()> {
        let old = self.root.join(LEGACY);
        if !old.try_exists()? {
            return Ok(());
        }
        let old_cache = old.join("cache");
        let old_lock = old.join("lock");
        for entry in fs::read_dir(&old)? {
            let entry = entry?;
            reject_link(&entry.path())?;
            let name = entry.file_name();
            let name = name.to_str().context("旧版助手目录有未知文件")?;
            let ty = entry.file_type()?;
            ensure!(
                (name == "cache" && ty.is_dir())
                    || (ty.is_file()
                        && (matches!(name, "lock" | INSTALLED | JOURNAL) || partial(name))),
                "旧版助手目录有未知内容，已保留 · {name}"
            );
        }
        let guard = if old_lock.try_exists()? {
            Some(lock(&old_lock, false)?)
        } else {
            None
        };
        let mut copies = Vec::new();
        let mut originals = HashSet::new();
        let mut rollback = self.pending()?;
        for name in [INSTALLED, JOURNAL] {
            let from = old.join(name);
            if let Some(bytes) = read_optional(&from)? {
                if name == INSTALLED {
                    let record: Installed = serde_json::from_slice(&bytes)?;
                    originals.extend(record.files.into_values().filter_map(|f| f.original));
                } else {
                    serde_json::from_slice::<Vec<Change>>(&bytes)?;
                    rollback = true;
                }
                copies.push((from, self.state.join(name), digest(&bytes)));
            }
        }
        if old_cache.try_exists()? {
            for entry in fs::read_dir(&old_cache)? {
                let entry = entry?;
                reject_link(&entry.path())?;
                ensure!(entry.file_type()?.is_file(), "旧版缓存中有未知目录，已保留");
                let name = entry
                    .file_name()
                    .into_string()
                    .map_err(|_| anyhow::anyhow!("无法识别旧版缓存名称"))?;
                if partial(&name) {
                    continue;
                }
                ensure!(hex_id(&name, 32), "旧版缓存中有未知文件，已保留 · {name}");
                let dest = if rollback || originals.contains(&name) {
                    &self.backups
                } else {
                    &self.cache
                };
                copies.push((entry.path(), dest.join(&name), name));
            }
        }
        for (from, to, id) in &copies {
            reject_link(to)?;
            ensure!(
                hash(from)?.as_ref() == Some(id),
                "旧版文件校验失败 · {}",
                from.display()
            );
            if to.try_exists()? {
                ensure!(
                    hash(to)?.as_ref() == Some(id),
                    "新旧记录冲突，已保留两份数据 · {}",
                    to.display()
                );
            } else {
                atomic(to, File::open(from)?, id)?;
            }
        }
        // Remove the metadata last so an interrupted migration can still
        // classify any remaining objects as backups or resumable downloads.
        for (from, _, _) in copies.into_iter().rev() {
            fs::remove_file(from)?;
        }
        if old_cache.try_exists()? {
            remove_partials(&old_cache)?;
            fs::remove_dir(old_cache)?;
        }
        remove_partials(&old)?;
        if let Some(file) = guard {
            drop(file);
            fs::remove_file(old_lock)?;
        }
        fs::remove_dir(old)?;
        Ok(())
    }

    pub(super) fn clean_after_commit(&self, installed: &Installed) -> Result<()> {
        ensure!(!self.pending()?, "写入尚未完成，不能清理备份");
        let keep: HashSet<_> = installed
            .files
            .values()
            .filter_map(|m| m.original.as_deref().filter(|id| *id != m.md5))
            .collect();
        for dir in [&self.cache, &self.backups] {
            remove_partials(dir)?;
            for entry in fs::read_dir(dir)? {
                let entry = entry?;
                let name = entry.file_name();
                let Some(id) = name.to_str().filter(|s| hex_id(s, 32)) else {
                    continue;
                };
                if dir == &self.backups && keep.contains(id) {
                    continue;
                }
                reject_link(&entry.path())?;
                fs::remove_file(entry.path())?;
            }
        }
        Ok(())
    }
}
