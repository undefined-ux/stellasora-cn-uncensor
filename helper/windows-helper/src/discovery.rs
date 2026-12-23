use everything_ipc::wm::{EverythingClient, RequestFlags};
use std::{
    fs,
    os::windows::fs::MetadataExt,
    path::{Path, PathBuf},
    sync::atomic::{AtomicBool, Ordering},
    thread,
};
use windows_sys::Win32::Storage::FileSystem::{
    FILE_ATTRIBUTE_REPARSE_POINT, GetDriveTypeW, GetLogicalDrives,
};

const DEFAULT: &str = r"YostarGames\StellaSora_CN";
pub const EXE: &str = "xtlr.exe";

fn drives(local_only: bool) -> Vec<PathBuf> {
    // SAFETY: GetLogicalDrives takes no pointers. The root passed to
    // GetDriveTypeW is a null-terminated UTF-16 drive name.
    let mask = unsafe { GetLogicalDrives() };
    (b'A'..=b'Z')
        .filter(|letter| mask & (1 << (letter - b'A')) != 0)
        .map(|letter| format!("{}:\\", letter as char))
        .filter(|root| {
            if !local_only {
                return true;
            }
            let wide: Vec<_> = root.encode_utf16().chain([0]).collect();
            // Removable, fixed and RAM disks. Avoid crawling remote shares.
            matches!(unsafe { GetDriveTypeW(wide.as_ptr()) }, 2 | 3 | 6)
        })
        .map(PathBuf::from)
        .collect()
}

fn defaults(roots: &[PathBuf]) -> Vec<PathBuf> {
    roots
        .iter()
        .map(|root| root.join(DEFAULT))
        .filter(|dir| dir.join(EXE).is_file())
        .collect()
}

fn indexed(roots: &[PathBuf]) -> Option<Vec<PathBuf>> {
    let client = EverythingClient::new().ok()?;
    let flag = RequestFlags::FullPathAndFileName;
    let list = client
        .query_wait("file:wholefilename:xtlr.exe")
        .request_flags(flag)
        .call()
        .ok()?;
    Some(
        list.iter()
            .filter_map(|item| {
                let path = PathBuf::from(item.get_str(flag)?.to_os_string());
                (roots.iter().any(|drive| path.starts_with(drive))
                    && path.file_name()?.eq_ignore_ascii_case(EXE)
                    && path.is_file())
                .then(|| path.parent().unwrap().to_owned())
            })
            .collect(),
    )
}

fn walk(root: &Path, stop: &AtomicBool) -> Vec<PathBuf> {
    let mut todo = vec![root.to_owned()];
    let mut found = Vec::new();
    while let Some(dir) = todo.pop() {
        let Ok(entries) = fs::read_dir(&dir) else {
            continue;
        };
        for entry in entries.flatten() {
            if stop.load(Ordering::Relaxed) {
                return Vec::new();
            }
            // Windows supplies these attributes with the directory entry.
            let Ok(meta) = entry.metadata() else { continue };
            if meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
                continue;
            }
            if meta.is_dir() {
                todo.push(entry.path());
            } else if meta.is_file() && entry.file_name().eq_ignore_ascii_case(EXE) {
                found.push(dir.clone());
            }
        }
    }
    found
}

pub fn find(stop: &AtomicBool, report: impl Fn(&str)) -> Vec<PathBuf> {
    let mut found = defaults(&drives(false));
    if found.is_empty() && !stop.load(Ordering::Relaxed) {
        let roots = drives(true);
        report("正在查询 Everything 索引…");
        found = indexed(&roots).unwrap_or_default();
        if found.is_empty() {
            report("正在搜索本机所有磁盘，可能需要几分钟…");
            found = thread::scope(|scope| {
                let jobs: Vec<_> = roots
                    .iter()
                    .map(|root| scope.spawn(move || walk(root, stop)))
                    .collect();
                jobs.into_iter()
                    .flat_map(|job| job.join().unwrap())
                    .collect()
            });
        }
    }
    found.sort();
    found.dedup();
    found
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn checks_each_default_and_finds_custom_copies() {
        let tmp = tempfile::tempdir().unwrap();
        let roots = ["C", "D"].map(|d| tmp.path().join(d));
        for root in &roots {
            fs::create_dir_all(root.join(DEFAULT)).unwrap();
            fs::write(root.join(DEFAULT).join(EXE), []).unwrap();
        }
        assert_eq!(defaults(&roots).len(), 2);
        let extra = roots[0].join("自定义");
        fs::create_dir(&extra).unwrap();
        fs::write(extra.join("XTLR.EXE"), []).unwrap();
        fs::write(tmp.path().join("xtlr.exe.bak"), []).unwrap();
        let hits = walk(tmp.path(), &AtomicBool::new(false));
        assert_eq!(hits.len(), 3);
        assert!(hits.contains(&extra));
        assert!(walk(tmp.path(), &AtomicBool::new(true)).is_empty());
    }
}
