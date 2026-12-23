use crate::{
    discovery::EXE,
    patch::{BUNDLES, Patch, SERVER, hash, hex_id, valid_name},
};
use anyhow::{Context, Result, bail, ensure};
use md5::{Digest, Md5};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::{
    collections::{BTreeMap, HashSet},
    fs::{self, File},
    io::{self, Write},
    os::windows::{
        fs::MetadataExt,
        io::{FromRawHandle, OwnedHandle},
    },
    path::{Path, PathBuf},
};
use tempfile::NamedTempFile;
use windows_sys::Win32::{
    Foundation::{ERROR_NO_MORE_FILES, INVALID_HANDLE_VALUE},
    Storage::FileSystem::FILE_ATTRIBUTE_REPARSE_POINT,
    System::Diagnostics::ToolHelp::*,
};

const INSTALLED: &str = "installed.json";
const JOURNAL: &str = "pending.json";
const CONFIG: &str = "client_config.ini";
const INDEX: &str = "file_versions.dat";
const KEY: &str = "PatchResServerUrl";
const PREFIX: &str = r"\Patch_Store\AssetBundles\";

pub fn idle() -> Result<()> {
    // SAFETY: the snapshot is owned until enumeration ends. The entry is
    // initialized with the required size before Windows fills the buffer.
    unsafe {
        let handle = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
        if handle == INVALID_HANDLE_VALUE {
            return Err(io::Error::last_os_error().into());
        }
        let _snapshot = OwnedHandle::from_raw_handle(handle);
        let mut entry = PROCESSENTRY32W {
            dwSize: size_of::<PROCESSENTRY32W>() as u32,
            ..Default::default()
        };
        let mut ok = Process32FirstW(handle, &mut entry);
        while ok != 0 {
            let end = entry
                .szExeFile
                .iter()
                .position(|&c| c == 0)
                .unwrap_or(entry.szExeFile.len());
            ensure!(
                !String::from_utf16_lossy(&entry.szExeFile[..end]).eq_ignore_ascii_case(EXE),
                "请完全退出星塔旅人后重试"
            );
            ok = Process32NextW(handle, &mut entry);
        }
        let err = io::Error::last_os_error();
        if err.raw_os_error() != Some(ERROR_NO_MORE_FILES as i32) {
            return Err(err.into());
        }
    }
    Ok(())
}

#[derive(Default, Serialize, Deserialize)]
struct Installed {
    release: String,
    files: BTreeMap<String, Managed>,
    original_config: bool,
    // An object preserves the distinction between an absent key and JSON null.
    original_url: serde_json::Map<String, Value>,
}

#[derive(Serialize, Deserialize)]
struct Managed {
    md5: String,
    original: Option<String>,
    rows: Vec<String>,
}

#[derive(Serialize, Deserialize)]
struct Change {
    name: String,
    before: Option<String>,
    after: Option<String>,
}

fn digest(data: &[u8]) -> String {
    format!("{:x}", Md5::digest(data))
}

fn read_optional(path: &Path) -> Result<Option<Vec<u8>>> {
    match fs::read(path) {
        Ok(bytes) => Ok(Some(bytes)),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e).with_context(|| path.display().to_string()),
    }
}

fn atomic(path: &Path, mut src: impl io::Read, expected: &str) -> Result<()> {
    let mut tmp = NamedTempFile::new_in(path.parent().unwrap())?;
    io::copy(&mut src, &mut tmp)?;
    tmp.flush()?;
    tmp.as_file().sync_all()?;
    ensure!(
        hash(tmp.path())?.as_deref() == Some(expected),
        "写入校验失败 · {}",
        path.display()
    );
    tmp.persist(path)
        .with_context(|| format!("无法替换 {}", path.display()))?;
    Ok(())
}

fn reject_link(path: &Path) -> Result<()> {
    match path.symlink_metadata() {
        Ok(meta) => ensure!(
            meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT == 0,
            "拒绝写入链接 · {}",
            path.display()
        ),
        Err(e) if e.kind() == io::ErrorKind::NotFound => (),
        Err(e) => return Err(e.into()),
    }
    Ok(())
}

mod storage;

pub struct Installer<'a> {
    root: &'a Path,
    state: PathBuf,
    pub cache: PathBuf,
    backups: PathBuf,
    _lock: File,
}

impl<'a> Installer<'a> {
    fn target(&self, name: &str) -> Result<PathBuf> {
        let path = match name {
            CONFIG | INDEX => self.root.join(name),
            // Older rollback journals used the game-relative file name.
            INSTALLED | ".stella-helper/installed.json" => self.state.join(INSTALLED),
            _ if valid_name(name) => self.root.join(BUNDLES).join(name),
            _ => bail!("安装记录中有非法文件名"),
        };
        reject_link(&path)?;
        Ok(path)
    }

    fn backup(&self, id: &str) -> Result<PathBuf> {
        ensure!(hex_id(id, 32), "无效的备份摘要");
        let path = self.backups.join(id);
        reject_link(&path)?;
        Ok(path)
    }

    fn source(&self, id: &str) -> Result<PathBuf> {
        let downloaded = self.object(id)?;
        if downloaded.try_exists()? {
            Ok(downloaded)
        } else {
            self.backup(id)
        }
    }

    fn object(&self, id: &str) -> Result<PathBuf> {
        ensure!(hex_id(id, 32), "无效的缓存摘要");
        let path = self.cache.join(id);
        reject_link(&path)?;
        Ok(path)
    }

    fn stage(
        &self,
        changes: &mut Vec<Change>,
        name: &str,
        before: Option<String>,
        after: Option<String>,
    ) -> Result<()> {
        if before == after {
            return Ok(());
        }
        let path = self.target(name)?;
        if let Some(id) = &before {
            let backup = self.backup(id)?;
            if hash(&backup)?.as_ref() != Some(id) {
                atomic(&backup, File::open(path)?, id)?;
            }
        }
        if let Some(id) = &after {
            ensure!(
                hash(&self.source(id)?)?.as_ref() == Some(id),
                "缓存缺失或已损坏 · {name}"
            );
        }
        changes.push(Change {
            name: name.into(),
            before,
            after,
        });
        Ok(())
    }

    fn stage_text(
        &self,
        changes: &mut Vec<Change>,
        name: &str,
        before: Option<&[u8]>,
        after: Option<&[u8]>,
    ) -> Result<()> {
        if before == after {
            return Ok(());
        }
        if let Some(data) = after {
            let id = digest(data);
            atomic(&self.object(&id)?, data, &id)?;
        }
        self.stage(changes, name, before.map(digest), after.map(digest))
    }

    fn write(&self, change: &Change, undo: bool) -> Result<()> {
        let path = self.target(&change.name)?;
        let (from, to) = if undo {
            (&change.after, &change.before)
        } else {
            (&change.before, &change.after)
        };
        let current = hash(&path)?;
        if undo && current == *to {
            return Ok(());
        }
        ensure!(current == *from, "文件已被外部修改 · {}", change.name);
        match to {
            Some(id) => {
                let input = if undo {
                    self.backup(id)?
                } else {
                    self.source(id)?
                };
                atomic(&path, File::open(input)?, id)?;
            }
            None => fs::remove_file(&path)?,
        }
        ensure!(hash(&path)? == *to, "复核失败 · {}", change.name);
        Ok(())
    }

    pub fn recover(&self) -> Result<()> {
        idle()?;
        let journal = self.state.join(JOURNAL);
        let changes: Vec<Change> = serde_json::from_slice(&fs::read(&journal)?)?;
        for change in changes.iter().rev() {
            self.write(change, true)?;
        }
        fs::remove_file(journal)?;
        Ok(())
    }

    pub fn apply(&self, patch: Option<&Patch>, report: impl Fn(String)) -> Result<()> {
        ensure!(!self.pending()?, "请先恢复上次未完成的写入");
        idle()?;
        if let Some(p) = patch {
            p.check_game(self.root)?;
        }
        let state = read_optional(&self.state.join(INSTALLED))?;
        ensure!(patch.is_some() || state.is_some(), "没有安装记录");
        let mut old: Installed = match &state {
            Some(raw) => serde_json::from_slice(raw).context("安装记录损坏")?,
            None => Installed::default(),
        };
        ensure!(
            old.files.keys().all(|n| valid_name(n)),
            "安装记录中有非法资源名"
        );
        let mut next = Installed::default();
        let config = read_optional(&self.root.join(CONFIG))?;
        let merged = merge_config(
            config.as_deref(),
            patch.is_some(),
            &old,
            &mut next,
            state.is_some(),
        )?;
        let index = fs::read_to_string(self.root.join(INDEX))
            .context("无法读取 file_versions.dat，请先完成官方资源更新")?;
        ensure!(
            !index.trim().is_empty() && !index.contains(['\0', '\u{fffd}']),
            "游戏版本记录异常"
        );
        let mut rows = BTreeMap::<String, Vec<String>>::new();
        let mut existing = BTreeMap::<String, Vec<String>>::new();
        for line in index.lines() {
            if let Some(key) = row_key(line) {
                existing.entry(key).or_default().push(line.to_owned());
            }
        }
        let mut changes = Vec::new();
        if let Some(p) = patch {
            next.release.clone_from(&p.release);
            fs::create_dir_all(self.root.join(BUNDLES))?;
            for (i, b) in p.files.iter().enumerate() {
                report(format!("核对资源与备份 · {} / {}", i + 1, p.files.len()));
                let current = hash(&self.target(&b.name)?)?;
                let key = b.name.to_ascii_lowercase();
                let mut managed = old.files.remove(&key).unwrap_or_else(|| Managed {
                    md5: String::new(),
                    original: current.clone(),
                    rows: existing.remove(&key).unwrap_or_default(),
                });
                managed.md5.clone_from(&b.md5);
                self.stage(&mut changes, &b.name, current, Some(b.md5.clone()))?;
                rows.insert(key.clone(), vec![format!("{PREFIX}{}|{}", b.name, b.md5)]);
                next.files.insert(key, managed);
            }
        }
        for (name, managed) in old.files {
            let current = hash(&self.target(&name)?)?;
            if current.as_ref().is_some_and(|id| *id != managed.md5)
                || existing.get(&name).is_some_and(|lines| {
                    lines
                        .iter()
                        .any(|line| line.split_once('|').is_none_or(|(_, id)| id != managed.md5))
                })
            {
                continue;
            }
            if current.is_some() {
                self.stage(&mut changes, &name, current, managed.original)?;
            } else if managed.original.is_some() {
                continue;
            }
            ensure!(
                managed
                    .rows
                    .iter()
                    .all(|line| !line.contains(['\r', '\n'])
                        && row_key(line).as_ref() == Some(&name)),
                "版本记录备份异常"
            );
            rows.insert(name, managed.rows);
        }
        let updated = merge_index(&index, &rows);
        self.stage_text(
            &mut changes,
            INDEX,
            Some(index.as_bytes()),
            Some(updated.as_bytes()),
        )?;
        self.stage_text(&mut changes, CONFIG, config.as_deref(), merged.as_deref())?;
        let new_state = patch.map(|_| serde_json::to_vec(&next)).transpose()?;
        self.stage_text(
            &mut changes,
            INSTALLED,
            state.as_deref(),
            new_state.as_deref(),
        )?;

        if let Some(p) = patch {
            p.check_game(self.root)?;
        }
        idle()?;
        let journal = self.state.join(JOURNAL);
        let bytes = serde_json::to_vec(&changes)?;
        atomic(&journal, &bytes[..], &digest(&bytes))?;
        let result: Result<()> = (|| {
            for (i, change) in changes.iter().enumerate() {
                report(format!("正在写入 · {} / {}", i + 1, changes.len()));
                idle()?;
                self.write(change, false)?;
            }
            fs::remove_file(&journal)?;
            Ok(())
        })();
        if let Err(err) = result {
            self.recover()
                .with_context(|| format!("{err:#}。未能自动回滚，请恢复上次写入"))?;
            return Err(err).context("已回滚本次写入");
        }
        self.clean_after_commit(&next)
            .context("文件已写入，但清理本地缓存失败")
    }
}

fn row_key(line: &str) -> Option<String> {
    let (name, _) = line.split_once('|')?;
    let (prefix, file) = name.split_at_checked(PREFIX.len())?;
    if !prefix.replace('/', r"\").eq_ignore_ascii_case(PREFIX) {
        return None;
    }
    Some(file.to_ascii_lowercase())
}

fn merge_index(index: &str, rows: &BTreeMap<String, Vec<String>>) -> String {
    let eol = if index.contains("\r\n") { "\r\n" } else { "\n" };
    let mut output = String::new();
    let mut seen = HashSet::new();
    for line in index.lines() {
        if let Some(key) = row_key(line).filter(|k| rows.contains_key(k)) {
            if seen.insert(key.clone()) {
                for row in &rows[&key] {
                    output.push_str(row);
                    output.push_str(eol);
                }
            }
        } else {
            output.push_str(line);
            output.push_str(eol);
        }
    }
    for (name, entries) in rows {
        if !seen.contains(name) {
            for row in entries {
                output.push_str(row);
                output.push_str(eol);
            }
        }
    }
    output
}

fn merge_config(
    raw: Option<&[u8]>,
    install: bool,
    old: &Installed,
    next: &mut Installed,
    updating: bool,
) -> Result<Option<Vec<u8>>> {
    let data = raw.unwrap_or(b"{}");
    let mut obj: serde_json::Map<String, Value> =
        serde_json::from_slice(data.strip_prefix(b"\xef\xbb\xbf").unwrap_or(data))
            .context("client_config.ini 必须是 JSON 对象，已停止写入")?;
    let ours = obj.get(KEY).and_then(Value::as_str) == Some(SERVER);
    if install {
        if ours && updating {
            next.original_url.clone_from(&old.original_url);
            next.original_config = old.original_config;
        } else {
            next.original_config = raw.is_some();
            if let Some(url) = obj.get(KEY) {
                next.original_url.insert(KEY.into(), url.clone());
            }
        }
        if ours {
            return Ok(raw.map(Vec::from));
        }
        obj.insert(KEY.into(), SERVER.into());
    } else {
        if !ours {
            return Ok(raw.map(Vec::from));
        }
        obj.remove(KEY);
        if let Some(url) = old.original_url.get(KEY) {
            obj.insert(KEY.into(), url.clone());
        }
        if obj.is_empty() && !old.original_config {
            return Ok(None);
        }
    }
    Ok(Some(serde_json::to_vec_pretty(&obj)?))
}

#[cfg(test)]
mod tests;
