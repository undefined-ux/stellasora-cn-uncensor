use crate::{
    discovery,
    download::Downloader,
    install::{self, Installer},
    patch::{self, Patch},
    settings::Concurrency,
};
use anyhow::{Result, ensure};
use async_channel::Sender;
use std::{
    path::PathBuf,
    sync::atomic::{AtomicBool, Ordering},
};

pub enum Job {
    Find,
    Check(PathBuf),
    Install(PathBuf, Patch, Concurrency),
    Remove(PathBuf),
    Recover(PathBuf),
}

pub enum Event {
    Candidates(Vec<PathBuf>),
    Selected(PathBuf),
    Version(u64, String),
    Status(Option<String>, bool),
    Patch(Patch),
    Message(String),
    Progress(usize),
    Writing,
    Finished(Result<String>),
}

impl Job {
    pub fn run(self, stop: &AtomicBool, channel: Sender<Event>) {
        let send = |e| {
            let _ = channel.try_send(e);
        };
        let report = |text| send(Event::Message(text));
        let job = if matches!(self, Self::Find) {
            let mut paths = discovery::find(stop, |s| report(s.into()));
            if stop.load(Ordering::Relaxed) {
                send(Event::Finished(Ok(
                    "已停止搜索，请手动选择游戏目录。".into()
                )));
                return;
            }
            if paths.len() != 1 {
                let message = if paths.is_empty() {
                    "未找到 xtlr.exe，请选择游戏目录。".into()
                } else {
                    format!("找到 {} 个 xtlr.exe，请选择要操作的游戏目录。", paths.len())
                };
                send(Event::Candidates(paths));
                send(Event::Finished(Ok(message)));
                return;
            }
            Self::Check(paths.pop().unwrap())
        } else {
            self
        };
        let root = match &job {
            Self::Find => unreachable!(),
            Self::Check(dir) | Self::Install(dir, ..) | Self::Remove(dir) | Self::Recover(dir) => {
                dir
            }
        };
        if matches!(job, Self::Check(_)) {
            send(Event::Selected(root.clone()));
        }
        let ins = match Installer::open(root) {
            Ok(ins) => ins,
            Err(e) => {
                send(Event::Finished(Err(e)));
                return;
            }
        };
        let status = || -> Result<()> {
            let pending = ins.pending()?;
            let installed = if pending { None } else { ins.installed()? };
            send(Event::Status(installed, pending));
            Ok(())
        };
        let result = (|| -> Result<String> {
            match &job {
                Self::Check(_) => {
                    status()?;
                    if ins.pending()? {
                        return Ok("上次写入未完成，请退出游戏并恢复。".into());
                    }
                    let (cn, client) = patch::game_version(root)?;
                    send(Event::Version(cn, client));
                    report("正在从 CNB 检查 Windows 补丁…".into());
                    let patch = Downloader::new(stop, &report)?.latest()?;
                    ensure!(!stop.load(Ordering::Relaxed), "已取消检查");
                    patch.check_game(root)?;
                    let installed = ins.installed()?.as_ref() == Some(&patch.release);
                    send(Event::Patch(patch));
                    if installed {
                        Ok("已安装当前版本，可重新校验并修复资源。".into())
                    } else {
                        Ok("版本匹配，已存在且校验通过的资源将跳过下载。".into())
                    }
                }
                Self::Install(_, patch, concurrency) => {
                    install::idle()?;
                    patch.check_game(root)?;
                    ensure!(!ins.pending()?, "请先恢复上次写入");
                    Downloader::new(stop, &report)?
                        .with_concurrency(concurrency.clone())
                        .prepare(root, &ins.cache, patch, |n| send(Event::Progress(n)))?;
                    ensure!(!stop.load(Ordering::Relaxed), "下载已暂停");
                    send(Event::Writing);
                    ins.apply(Some(patch), report)?;
                    Ok("安装完成，可以从官方启动器启动游戏。".into())
                }
                Self::Remove(_) => {
                    ins.apply(None, report)?;
                    Ok("已移除助手安装的补丁，保留外部改动。".into())
                }
                Self::Recover(_) => {
                    ins.recover()?;
                    Ok("已恢复上次写入前的状态，请重新检查更新。".into())
                }
                Self::Find => unreachable!(),
            }
        })();
        let refreshed = status();
        send(Event::Finished(
            result.and_then(|message| refreshed.map(|_| message)),
        ));
    }
}
