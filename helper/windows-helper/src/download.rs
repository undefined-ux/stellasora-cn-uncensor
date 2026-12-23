use crate::patch::{BUNDLES, Bundle, Patch, hex_id};
use crate::settings::{Concurrency, MAX_WORKERS};
use anyhow::{Context, Result, bail, ensure};
use md5::{Digest, Md5};
use reqwest::blocking::{Client, RequestBuilder, Response};
use serde_json::{Value, json};
use sha2::Sha256;
use std::{
    collections::HashMap,
    io::{Cursor, Read, Write},
    path::Path,
    sync::{
        Condvar, Mutex,
        atomic::{AtomicBool, AtomicUsize, Ordering},
        mpsc,
    },
    thread,
    time::{Duration, Instant, SystemTime},
};
use tempfile::NamedTempFile;

const REPO: &str = "https://cnb.cool/undefined-ux/stellasora-cn-uncensor";
const LFS: &str = "application/vnd.git-lfs+json";
const POINTER: &[u8] = b"version https://git-lfs.github.com/spec/v1";
const LFS_BATCH_SIZE: usize = 16;

struct Lookup {
    oid: String,
    size: u64,
    reply: mpsc::Sender<Result<String>>,
}

#[derive(Debug)]
struct RateLimit(Duration);
impl std::fmt::Display for RateLimit {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("CNB 限流")
    }
}
impl std::error::Error for RateLimit {}

fn retry_after(value: &str) -> Duration {
    if let Ok(n) = value.parse() {
        return Duration::from_secs(n);
    }
    httpdate::parse_http_date(value)
        .ok()
        .and_then(|t| t.duration_since(SystemTime::now()).ok())
        .unwrap_or_default()
}

fn text(response: Response) -> Result<String> {
    let mut out = String::new();
    response.take(2097153).read_to_string(&mut out)?;
    ensure!(out.len() <= 2097152, "响应过大");
    Ok(out)
}

pub struct Downloader<'a> {
    client: Client,
    stop: &'a AtomicBool,
    wait_until: Mutex<Instant>,
    concurrency: Concurrency,
    server_limit: AtomicUsize,
    transfers: AtomicUsize,
    traffic: Mutex<(Instant, usize)>,
    report: &'a (dyn Fn(String) + Sync),
}

impl<'a> Downloader<'a> {
    pub fn new(stop: &'a AtomicBool, report: &'a (dyn Fn(String) + Sync)) -> Result<Self> {
        let client = Client::builder()
            .https_only(true)
            .connect_timeout(Duration::from_secs(12))
            .timeout(Duration::from_secs(120))
            .user_agent("StellaHelper/Windows")
            .build()?;
        Ok(Self {
            client,
            stop,
            wait_until: Mutex::new(Instant::now()),
            concurrency: Concurrency::default(),
            server_limit: AtomicUsize::new(MAX_WORKERS),
            transfers: AtomicUsize::new(0),
            traffic: Mutex::new((Instant::now(), 0)),
            report,
        })
    }

    fn limit(&self) -> usize {
        self.concurrency
            .get()
            .min(self.server_limit.load(Ordering::Relaxed))
    }

    pub fn with_concurrency(mut self, concurrency: Concurrency) -> Self {
        self.concurrency = concurrency;
        self
    }

    fn active(&self) -> Result<()> {
        ensure!(!self.stop.load(Ordering::Relaxed), "操作已暂停");
        Ok(())
    }

    fn sleep(&self, until: Instant) -> Result<()> {
        while Instant::now() < until {
            self.active()?;
            thread::sleep(
                Duration::from_millis(100).min(until.saturating_duration_since(Instant::now())),
            );
        }
        Ok(())
    }

    fn fetch(&self, request: RequestBuilder) -> Result<Response> {
        loop {
            self.active()?;
            let until = *self.wait_until.lock().unwrap();
            if until <= Instant::now() {
                break;
            }
            self.sleep(until)?;
        }
        let response = request.send().map_err(reqwest::Error::without_url)?;
        if response.status() == 429 {
            let wait = response
                .headers()
                .get("Retry-After")
                .and_then(|v| v.to_str().ok())
                .map(retry_after)
                .unwrap_or_default();
            return Err(RateLimit(wait).into());
        }
        ensure!(response.status() == 200, "HTTP {}", response.status());
        Ok(response)
    }

    fn retry<T>(&self, name: &str, mut run: impl FnMut() -> Result<T>) -> Result<T> {
        let mut failures = 0;
        let mut backoff = 2;
        loop {
            self.active()?;
            let err = match run() {
                Ok(value) => return Ok(value),
                Err(err) => err,
            };
            self.active()?;
            if let Some(limit) = err.downcast_ref::<RateLimit>() {
                let wait = Duration::from_secs(backoff).max(limit.0);
                let until = Instant::now()
                    .checked_add(wait)
                    .context("服务器等待时间无效")?;
                let mut gate = self.wait_until.lock().unwrap();
                if *gate <= Instant::now() {
                    self.server_limit
                        .store((self.limit() / 2).max(1), Ordering::Relaxed);
                }
                *gate = (*gate).max(until);
                drop(gate);
                (self.report)(format!("CNB 限流，{} 秒后重试", wait.as_secs()));
                backoff = (backoff * 2).min(120);
            } else {
                if failures == 3 {
                    return Err(err).context(format!("{name} 重试 3 次后仍失败"));
                }
                failures += 1;
                (self.report)(format!("正在重试 {failures}/3 · {name}"));
                self.sleep(Instant::now() + Duration::from_secs(1 << (failures - 1)))?;
            }
        }
    }

    fn raw(&self, path: &str) -> Result<Response> {
        self.fetch(self.client.get(format!("{REPO}/-/git/raw/patch/{path}")))
    }

    pub fn latest(&self) -> Result<Patch> {
        let versions = self.retry("版本信息", || text(self.raw("versions.json")?))?;
        let mani = self.retry("Windows 清单", || text(self.raw("win/ss_win.mani")?))?;
        Patch::parse(&versions, &mani)
    }

    fn resolve(&self, batch: &[Lookup]) -> Result<Value> {
        let objects: Vec<_> = batch
            .iter()
            .map(|item| json!({"oid":item.oid, "size":item.size}))
            .collect();
        let request = self
            .client
            .post(format!("{REPO}.git/info/lfs/objects/batch"))
            .header("Accept", LFS)
            .header("Content-Type", LFS)
            .json(&json!({"operation":"download","transfers":["basic"],"objects":objects}));
        let result: Value = serde_json::from_str(&text(self.fetch(request)?)?)?;
        ensure!(result["objects"].is_array(), "LFS 响应格式异常");
        Ok(result)
    }

    fn address(result: &Value, oid: &str) -> Result<String> {
        let obj = result["objects"]
            .as_array()
            .and_then(|items| items.iter().find(|v| v["oid"] == oid))
            .context("LFS 响应缺少请求的对象")?;
        if obj["error"]["code"] == 429 {
            return Err(RateLimit(Duration::ZERO).into());
        }
        ensure!(
            obj["oid"] == oid && obj.get("error").is_none(),
            "LFS 对象异常"
        );
        Ok(obj["actions"]["download"]["href"]
            .as_str()
            .context("缺少 LFS 下载地址")?
            .into())
    }

    // Coalesce lookups arriving close together without waiting for slow files.
    // Each worker has at most one outstanding request and owns its retry budget.
    fn batch_loop(&self, inbox: mpsc::Receiver<Lookup>) {
        while let Ok(first) = inbox.recv() {
            let mut batch = vec![first];
            let end = Instant::now() + Duration::from_millis(60);
            while batch.len() < LFS_BATCH_SIZE {
                let Ok(next) = inbox.recv_timeout(end.saturating_duration_since(Instant::now()))
                else {
                    break;
                };
                batch.push(next);
            }
            let result = self.resolve(&batch);
            for item in batch {
                let response = match &result {
                    Ok(json) => Self::address(json, &item.oid),
                    Err(e) => match e.downcast_ref::<RateLimit>() {
                        Some(limit) => Err(RateLimit(limit.0).into()),
                        None => Err(anyhow::anyhow!("{e:#}")),
                    },
                };
                let _ = item.reply.send(response);
            }
        }
    }

    fn save_payload(
        &self,
        input: impl Read,
        cache: &Path,
        file: &Bundle,
        oid: Option<&str>,
    ) -> Result<()> {
        self.transfers.fetch_add(1, Ordering::Relaxed);
        let result = save(input, cache, file, oid, self.stop, |n| {
            let mut stats = self.traffic.lock().unwrap();
            stats.1 += n;
            let elapsed = stats.0.elapsed().as_secs_f64();
            if elapsed >= 0.5 {
                let speed = stats.1 as f64 / elapsed / 1048576.;
                let active = self.transfers.load(Ordering::Relaxed);
                *stats = (Instant::now(), 0);
                (self.report)(format!(
                    "正在下载 · {active} 个文件并发传输 · {speed:.2} MiB/s"
                ));
            }
        });
        self.transfers.fetch_sub(1, Ordering::Relaxed);
        result
    }

    fn download(&self, cache: &Path, file: &Bundle, lookups: &mpsc::Sender<Lookup>) -> Result<()> {
        let mut oid = None;
        let mut url = None;
        self.retry(&file.name, || {
            if oid.is_none() {
                let mut response = self.raw(&format!("win/{}", file.name))?;
                let mut head = Vec::new();
                response.by_ref().take(1025).read_to_end(&mut head)?;
                if !head.starts_with(POINTER) {
                    return self.save_payload(Cursor::new(head).chain(response), cache, file, None);
                }
                oid = Some(parse_pointer(&head, file.size)?);
            }
            let id = oid.as_deref().unwrap();
            if url.is_none() {
                let (reply, rx) = mpsc::channel();
                lookups
                    .send(Lookup {
                        oid: id.to_owned(),
                        size: file.size,
                        reply,
                    })
                    .context("LFS 任务已结束")?;
                url = Some(rx.recv()??);
            }
            let response = self
                .fetch(self.client.get(url.as_deref().unwrap()))
                .inspect_err(|e| {
                    if !e.is::<RateLimit>() {
                        url = None;
                    }
                })?;
            self.save_payload(response, cache, file, Some(id))
        })
    }

    pub fn prepare(
        &self,
        root: &Path,
        cache: &Path,
        patch: &Patch,
        progress: impl Fn(usize) + Sync,
    ) -> Result<()> {
        let mut groups = HashMap::new();
        for file in &patch.files {
            groups.entry(&file.md5).or_insert_with(Vec::new).push(file);
        }
        // Start large files early to avoid leaving one long transfer at the end.
        let mut groups: Vec<_> = groups.into_values().collect();
        groups.sort_by_key(|g| g[0].size);
        let workers = MAX_WORKERS.min(groups.len());
        let queue = Mutex::new((groups, 0usize));
        let available = Condvar::new();
        let done = AtomicUsize::new(0);
        let error = Mutex::new(None);
        thread::scope(|scope| {
            let (tx, rx) = mpsc::channel();
            scope.spawn(move || self.batch_loop(rx));
            let worker = |lookups: mpsc::Sender<Lookup>| {
                loop {
                    // Recheck the live preference while waiting. Lowering it never
                    // interrupts a file that is already being transferred.
                    let group = {
                        let mut state = queue.lock().unwrap();
                        loop {
                            let (pending, active) = &mut *state;
                            if pending.is_empty() || self.active().is_err() {
                                return;
                            }
                            if *active < self.limit() {
                                *active += 1;
                                break pending.pop().unwrap();
                            }
                            state = available
                                .wait_timeout(state, Duration::from_millis(120))
                                .unwrap()
                                .0;
                        }
                    };
                    let file = group[0];
                    let result = (|| {
                        if self.transfers.load(Ordering::Relaxed) == 0 {
                            (self.report)(format!("正在校验 · {}", file.name));
                        }
                        if file.matches(&cache.join(&file.md5))? {
                            return Ok(());
                        }
                        for candidate in &group {
                            let path = root.join(BUNDLES).join(&candidate.name);
                            if candidate.matches(&path)? {
                                if group.len() == 1 {
                                    return Ok(());
                                }
                                return save(
                                    std::fs::File::open(path)?,
                                    cache,
                                    file,
                                    None,
                                    self.stop,
                                    |_| {},
                                );
                            }
                        }
                        if self.transfers.load(Ordering::Relaxed) == 0 {
                            (self.report)(format!("正在下载 · {}", file.name));
                        }
                        self.download(cache, file, &lookups)
                    })();
                    if let Err(err) = result {
                        error.lock().unwrap().get_or_insert(err);
                        self.stop.store(true, Ordering::Relaxed);
                        available.notify_all();
                        return;
                    }
                    progress(done.fetch_add(group.len(), Ordering::Relaxed) + group.len());
                    queue.lock().unwrap().1 -= 1;
                    available.notify_one();
                }
            };
            for _ in 0..workers {
                let sender = tx.clone();
                scope.spawn(move || worker(sender));
            }
            drop(tx);
        });
        if let Some(err) = error.into_inner().unwrap() {
            return Err(err);
        }
        self.active()
    }
}

fn parse_pointer(head: &[u8], size: u64) -> Result<String> {
    ensure!(head.len() <= 1024, "LFS 指针过长");
    let mut lines = std::str::from_utf8(head)?.lines();
    ensure!(
        lines.next().is_some_and(|s| s.as_bytes() == POINTER),
        "LFS 指针异常"
    );
    let id = lines
        .next()
        .and_then(|s| s.strip_prefix("oid sha256:"))
        .context("缺少 LFS 摘要")?;
    ensure!(
        hex_id(id, 64)
            && lines.next() == Some(format!("size {size}").as_str())
            && lines.next().is_none(),
        "LFS 指针异常"
    );
    Ok(id.to_owned())
}

fn save(
    mut input: impl Read,
    cache: &Path,
    file: &Bundle,
    oid: Option<&str>,
    stop: &AtomicBool,
    on_bytes: impl Fn(usize),
) -> Result<()> {
    let mut tmp = NamedTempFile::new_in(cache)?;
    let mut md5 = Md5::new();
    let mut sha = Sha256::new();
    let mut bytes = 0;
    let mut buf = [0; 65536];
    loop {
        ensure!(!stop.load(Ordering::Relaxed), "下载已暂停");
        let n = input.read(&mut buf)?;
        if n == 0 {
            break;
        }
        bytes += n as u64;
        on_bytes(n);
        if bytes > file.size {
            bail!("资源超过清单大小");
        }
        md5.update(&buf[..n]);
        if oid.is_some() {
            sha.update(&buf[..n]);
        }
        tmp.write_all(&buf[..n])?;
    }
    ensure!(
        bytes == file.size && format!("{:x}", md5.finalize()) == file.md5,
        "大小或 MD5 校验失败"
    );
    if let Some(id) = oid {
        ensure!(
            format!("{:x}", sha.finalize()) == id,
            "LFS SHA-256 校验失败"
        );
    }
    tmp.persist(cache.join(&file.md5))?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::patch::{MANI, VERSIONS};

    #[test]
    fn changes_worker_limit_without_interrupting_active_files() -> Result<()> {
        let temp = tempfile::tempdir()?;
        let root = temp.path();
        let mut patch = Patch::parse(VERSIONS, MANI)?;
        patch.files.clear();
        for i in 0..34u8 {
            let md5 = format!("{:x}", Md5::digest([i]));
            std::fs::write(root.join(&md5), [i])?;
            patch.files.push(Bundle {
                name: format!("{i}.unity3d"),
                md5,
                size: 1,
            });
        }
        let stop = AtomicBool::new(false);
        let setting = Concurrency::default();
        let client = Downloader::new(&stop, &|_| {})?.with_concurrency(setting.clone());
        let (entered, arrivals) = mpsc::channel();
        let wait = Duration::from_secs(5);
        // Hold each worker at its progress callback so the test counts actual
        // occupied slots without making any network requests.
        thread::scope(|scope| -> Result<()> {
            let task = scope.spawn(|| {
                client.prepare(root, root, &patch, |_| {
                    let (release, resume) = mpsc::channel();
                    let _ = entered.send(release);
                    let _ = resume.recv_timeout(wait);
                })
            });
            let mut held = vec![];
            for _ in 0..4 {
                held.push(arrivals.recv_timeout(wait)?);
            }
            assert!(arrivals.recv_timeout(Duration::from_millis(200)).is_err());
            setting.set(32);
            for _ in 4..32 {
                held.push(arrivals.recv_timeout(wait)?);
            }
            assert!(arrivals.recv_timeout(Duration::from_millis(200)).is_err());
            setting.set(1);
            for release in held {
                release.send(())?;
            }
            let last = arrivals.recv_timeout(wait)?;
            assert!(arrivals.recv_timeout(Duration::from_millis(200)).is_err());
            last.send(())?;
            arrivals.recv_timeout(wait)?.send(())?;
            task.join().unwrap()
        })?;
        assert_eq!(client.limit(), 1);
        Ok(())
    }

    #[test]
    fn maps_batched_addresses_by_oid() -> Result<()> {
        let result = json!({"objects":[
            {"oid":"b","actions":{"download":{"href":"https://example.com/b"}}},
            {"oid":"a","actions":{"download":{"href":"https://example.com/a"}}},
            {"oid":"c","error":{"code":429}}
        ]});
        assert_eq!(Downloader::address(&result, "a")?, "https://example.com/a");
        assert!(
            Downloader::address(&result, "c")
                .unwrap_err()
                .is::<RateLimit>()
        );
        assert!(Downloader::address(&result, "missing").is_err());
        Ok(())
    }

    #[test]
    fn verifies_before_publishing() -> Result<()> {
        let tmp = tempfile::tempdir()?;
        let file = &Patch::parse(VERSIONS, MANI)?.files[0];
        let stop = AtomicBool::new(false);
        let oid = format!("{:x}", Sha256::digest(b"abc"));
        let pointer =
            format!("version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize 3\n");
        assert_eq!(parse_pointer(pointer.as_bytes(), 3)?, oid);
        assert!(parse_pointer(pointer.as_bytes(), 4).is_err());
        for data in ["ab", "abd", "abcd"] {
            assert!(save(data.as_bytes(), tmp.path(), file, None, &stop, |_| {}).is_err());
        }
        assert!(
            save(
                &b"abc"[..],
                tmp.path(),
                file,
                Some(&"0".repeat(64)),
                &stop,
                |_| {}
            )
            .is_err()
        );
        assert_eq!(tmp.path().read_dir()?.count(), 0);
        save(&b"abc"[..], tmp.path(), file, Some(&oid), &stop, |_| {})?;
        assert!(file.matches(&tmp.path().join(&file.md5))?);
        Ok(())
    }

    #[test]
    #[ignore = "需要从 CNB 下载 12 个样本"]
    fn live_speed() -> Result<()> {
        let tmp = tempfile::tempdir()?;
        let stop = AtomicBool::new(false);
        let client = Downloader::new(&stop, &|s| println!("{s}"))?;
        let mut patch = client.latest()?;
        patch.files.sort_by_key(|f| f.size);
        patch.files.truncate(12);
        let bytes: u64 = patch.files.iter().map(|f| f.size).sum();
        let start = Instant::now();
        client.prepare(tmp.path(), tmp.path(), &patch, |_| {})?;
        println!("{} B in {:.2}s", bytes, start.elapsed().as_secs_f64());
        for f in &patch.files {
            assert!(f.matches(&tmp.path().join(&f.md5))?);
        }
        Ok(())
    }

    #[test]
    #[ignore = "需要访问 CNB"]
    fn live_cnb() -> Result<()> {
        let tmp = tempfile::tempdir()?;
        let stop = AtomicBool::new(false);
        let client = Downloader::new(&stop, &|m| println!("{m}"))?;
        let patch = client.latest()?;
        let sample = patch.files.iter().min_by_key(|b| b.size).unwrap();
        println!(
            "{} · {} 个资源 · {} ({} B)",
            patch.release,
            patch.files.len(),
            sample.name,
            sample.size
        );
        // Exercise the download, Windows install and removal together without
        // discovering or opening the user's actual game directory.
        let root = tmp.path();
        std::fs::write(root.join(crate::discovery::EXE), [])?;
        std::fs::create_dir(root.join("Persistent_Store"))?;
        std::fs::write(
            root.join(crate::patch::MANIFEST),
            format!("$RES_VER:{}\n$CLIENT_VER:{}\n", patch.cn, patch.client),
        )?;
        std::fs::write(root.join("file_versions.dat"), "other|preserved\r\n")?;
        let data = tempfile::tempdir()?;
        let ins = crate::install::Installer::open_in(root, data.path())?;
        let mut subset = patch.clone();
        subset.files = vec![sample.clone()];
        client.prepare(root, &ins.cache, &subset, |n| assert_eq!(n, 1))?;
        ins.apply(Some(&subset), drop)?;
        let path = root.join(BUNDLES).join(&sample.name);
        assert!(sample.matches(&path)?);
        ins.apply(None, drop)?;
        assert!(!path.exists() && !root.join("client_config.ini").exists());
        Ok(())
    }
}
