use crate::patch::{BUNDLES, Bundle, Patch, hex_id};
use crate::settings::{Concurrency, MAX_WORKERS};
use anyhow::{Context, Result, bail, ensure};
use flate2::read::GzDecoder;
use md5::{Digest, Md5};
use reqwest::blocking::{Client, RequestBuilder, Response};
use serde_json::{Value, json};
use sha2::Sha256;
use std::{
    collections::{HashMap, HashSet},
    io::{self, Cursor, Read, Write},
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
const ARCHIVE_NAME: &str = "patch-windows.tar.gz";
const ARCHIVE_PREFIX: &str = "patch/win/";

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

#[derive(Debug)]
struct NotFound;
impl std::fmt::Display for NotFound {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("HTTP 404")
    }
}
impl std::error::Error for NotFound {}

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

fn should_use_archive(missing_bytes: u64, total_bytes: u64) -> bool {
    total_bytes > 0 && u128::from(missing_bytes) * 2 > u128::from(total_bytes)
}

fn parse_sha256(content: &str, expected_name: &str) -> Result<String> {
    let mut parts = content.split_whitespace();
    let hash = parts.next().context("校验文件为空")?.to_ascii_lowercase();
    let name = parts
        .next()
        .context("校验文件缺少文件名")?
        .trim_start_matches('*');
    ensure!(
        hex_id(&hash, 64) && name == expected_name,
        "全量包校验文件格式异常"
    );
    Ok(hash)
}

pub struct Downloader<'a> {
    repo: String,
    client: Client,
    archive_client: Client,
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
        Self::build(REPO.to_owned(), true, stop, report)
    }

    fn build(
        repo: String,
        https_only: bool,
        stop: &'a AtomicBool,
        report: &'a (dyn Fn(String) + Sync),
    ) -> Result<Self> {
        let client = Client::builder()
            .https_only(https_only)
            .connect_timeout(Duration::from_secs(12))
            .timeout(Duration::from_secs(120))
            .user_agent("StellaHelper/Windows")
            .build()?;
        let archive_client = Client::builder()
            .https_only(https_only)
            .connect_timeout(Duration::from_secs(12))
            .tcp_keepalive(Duration::from_secs(30))
            .timeout(None)
            .user_agent("StellaHelper/Windows")
            .build()?;
        Ok(Self {
            repo,
            client,
            archive_client,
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
        if response.status() == 404 {
            return Err(NotFound.into());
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
            } else if err.is::<NotFound>() {
                return Err(err);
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
        self.fetch(
            self.client
                .get(format!("{}/-/git/raw/patch/{path}", self.repo)),
        )
    }

    fn release_asset_url(&self, release: &str, asset: &str) -> String {
        format!("{}/-/releases/download/patch-{release}/{asset}", self.repo)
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
            .post(format!("{}.git/info/lfs/objects/batch", self.repo))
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

    fn group_ready(&self, root: &Path, cache: &Path, group: &[&Bundle]) -> Result<bool> {
        let file = group[0];
        if file.matches(&cache.join(&file.md5))? {
            return Ok(true);
        }
        for candidate in group {
            let path = root.join(BUNDLES).join(&candidate.name);
            if candidate.matches(&path)? {
                if group.len() > 1 {
                    save(
                        std::fs::File::open(path)?,
                        cache,
                        file,
                        None,
                        self.stop,
                        |_| {},
                    )?;
                }
                return Ok(true);
            }
        }
        Ok(false)
    }

    fn download_archive(
        &self,
        cache: &Path,
        patch: &Patch,
        missing: &mut HashMap<String, Vec<&Bundle>>,
        total_bytes: u64,
        done: &AtomicUsize,
        progress: &(impl Fn(usize) + Sync),
    ) -> Result<()> {
        let sha_url = self.release_asset_url(&patch.release, &format!("{ARCHIVE_NAME}.sha256"));
        let sha_text = self.retry("全量包校验信息", || {
            text(self.fetch(self.client.get(&sha_url))?)
        })?;
        let expected_sha = parse_sha256(&sha_text, ARCHIVE_NAME)?;
        let archive_url = self.release_asset_url(&patch.release, ARCHIVE_NAME);

        self.retry("Windows 全量包", || {
            let remaining_bytes: u64 = missing.values().map(|g| g[0].size).sum();
            if !should_use_archive(remaining_bytes, total_bytes) {
                return Ok(());
            }
            (self.report)("缺失超过 50%，正在下载全量补丁包…".into());
            let response = self.fetch(self.archive_client.get(&archive_url))?;
            let archive_len = response.content_length();
            let mut received = 0u64;
            let mut last_tick = Instant::now();
            let mut window_bytes = 0usize;
            let mut stream = CountingShaReader::new(response, self.stop, |n| {
                received += n as u64;
                window_bytes += n;
                let elapsed = last_tick.elapsed().as_secs_f64();
                if elapsed >= 0.5 {
                    let speed = window_bytes as f64 / elapsed / 1048576.;
                    last_tick = Instant::now();
                    window_bytes = 0;
                    let msg = match archive_len {
                        Some(total) if total > 0 => format!(
                            "正在下载全量包 · {:.1}/{:.1} MiB · {speed:.2} MiB/s",
                            received as f64 / 1048576.,
                            total as f64 / 1048576.,
                        ),
                        _ => format!(
                            "正在下载全量包 · {:.1} MiB · {speed:.2} MiB/s",
                            received as f64 / 1048576.,
                        ),
                    };
                    (self.report)(msg);
                }
            });

            {
                let mut decoder = GzDecoder::new(&mut stream);
                extract_tar_bundles(&mut decoder, cache, missing, self.stop, |count| {
                    progress(done.fetch_add(count, Ordering::Relaxed) + count);
                })?;
                drain_checked(&mut decoder, self.stop)?;
            }
            drain_checked(&mut stream, self.stop)?;
            let actual_sha = stream.finalize_hex();
            ensure!(actual_sha == expected_sha, "全量包 SHA-256 校验失败");
            Ok(())
        })
    }

    fn run_per_file(
        &self,
        root: &Path,
        cache: &Path,
        mut groups: Vec<Vec<&Bundle>>,
        done: &AtomicUsize,
        progress: &(impl Fn(usize) + Sync),
    ) -> Result<()> {
        if groups.is_empty() {
            return self.active();
        }
        // Start large files early to avoid leaving one long transfer at the end.
        groups.sort_by_key(|g| g[0].size);
        let workers = MAX_WORKERS.min(groups.len());
        let queue = Mutex::new((groups, 0usize));
        let available = Condvar::new();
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
                        if self.group_ready(root, cache, &group)? {
                            return Ok(());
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

    pub fn prepare(
        &self,
        root: &Path,
        cache: &Path,
        patch: &Patch,
        progress: impl Fn(usize) + Sync,
    ) -> Result<()> {
        let mut by_md5: HashMap<&str, Vec<&Bundle>> = HashMap::new();
        for file in &patch.files {
            by_md5.entry(file.md5.as_str()).or_default().push(file);
        }
        let groups: Vec<Vec<&Bundle>> = by_md5.into_values().collect();
        let total_bytes: u64 = groups.iter().map(|g| g[0].size).sum();

        // Quick metadata pre-check to decide whether missing payloads exceed 50%.
        // Exact hash validation still runs before skipping any local file.
        let estimated_missing: u64 = groups
            .iter()
            .filter(|g| !quick_present(root, cache, g))
            .map(|g| g[0].size)
            .sum();

        let done = AtomicUsize::new(0);
        if !should_use_archive(estimated_missing, total_bytes) {
            return self.run_per_file(root, cache, groups, &done, &progress);
        }

        // Verify local files accurately before deciding to fetch the full archive.
        let mut missing_map: HashMap<String, Vec<&Bundle>> = HashMap::new();
        for group in groups {
            self.active()?;
            (self.report)(format!("正在校验 · {}", group[0].name));
            if self.group_ready(root, cache, &group)? {
                progress(done.fetch_add(group.len(), Ordering::Relaxed) + group.len());
            } else {
                missing_map.insert(group[0].md5.clone(), group);
            }
        }
        let missing_bytes: u64 = missing_map.values().map(|g| g[0].size).sum();
        if should_use_archive(missing_bytes, total_bytes)
            && let Err(err) = self.download_archive(
                cache,
                patch,
                &mut missing_map,
                total_bytes,
                &done,
                &progress,
            )
        {
            self.active()?;
            (self.report)(format!("全量包不可用（{err:#}），改用逐文件下载…"));
        }

        let remaining: Vec<Vec<&Bundle>> = missing_map.into_values().collect();
        self.run_per_file(root, cache, remaining, &done, &progress)
    }
}

fn quick_present(root: &Path, cache: &Path, group: &[&Bundle]) -> bool {
    let size = group[0].size;
    let cached = cache.join(&group[0].md5);
    if cached.is_file() && cached.metadata().is_ok_and(|m| m.len() == size) {
        return true;
    }
    group.iter().any(|candidate| {
        let path = root.join(BUNDLES).join(&candidate.name);
        path.is_file() && path.metadata().is_ok_and(|m| m.len() == size)
    })
}

struct CountingShaReader<'a, R, F> {
    inner: R,
    sha: Sha256,
    stop: &'a AtomicBool,
    on_bytes: F,
}

impl<'a, R, F> CountingShaReader<'a, R, F> {
    fn new(inner: R, stop: &'a AtomicBool, on_bytes: F) -> Self {
        Self {
            inner,
            sha: Sha256::new(),
            stop,
            on_bytes,
        }
    }

    fn finalize_hex(self) -> String {
        format!("{:x}", self.sha.finalize())
    }
}

impl<R: Read, F: FnMut(usize)> Read for CountingShaReader<'_, R, F> {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        if self.stop.load(Ordering::Relaxed) {
            return Err(io::Error::new(io::ErrorKind::Interrupted, "下载已暂停"));
        }
        let n = self.inner.read(buf)?;
        if n > 0 {
            self.sha.update(&buf[..n]);
            (self.on_bytes)(n);
        }
        Ok(n)
    }
}

fn drain_checked(reader: &mut impl Read, stop: &AtomicBool) -> Result<()> {
    let mut buf = [0u8; 65536];
    loop {
        ensure!(!stop.load(Ordering::Relaxed), "下载已暂停");
        if reader.read(&mut buf)? == 0 {
            return Ok(());
        }
    }
}

fn skip_exact(reader: &mut impl Read, mut remaining: u64, stop: &AtomicBool) -> Result<()> {
    let mut buf = [0u8; 65536];
    while remaining > 0 {
        ensure!(!stop.load(Ordering::Relaxed), "下载已暂停");
        let want = remaining.min(buf.len() as u64) as usize;
        let n = reader.read(&mut buf[..want])?;
        ensure!(n > 0, "全量包提前结束");
        remaining -= n as u64;
    }
    Ok(())
}

fn read_tar_size(field: &[u8]) -> Result<u64> {
    if field.first().is_some_and(|&b| b & 0x80 != 0) {
        let mut value = u64::from(field[0] & 0x7f);
        for &b in &field[1..] {
            value = value.checked_shl(8).context("TAR 大小溢出")? | u64::from(b);
        }
        return Ok(value);
    }
    let text =
        std::str::from_utf8(field)?.trim_matches(|c: char| c == '\0' || c.is_ascii_whitespace());
    if text.is_empty() {
        return Ok(0);
    }
    u64::from_str_radix(text, 8).context("TAR 大小格式异常")
}

fn verify_tar_checksum(header: &[u8; 512]) -> Result<()> {
    let expected = read_tar_size(&header[148..156])?;
    let mut sum = 0u64;
    for (idx, &b) in header.iter().enumerate() {
        sum += if (148..156).contains(&idx) {
            u64::from(b' ')
        } else {
            u64::from(b)
        };
    }
    ensure!(sum == expected, "TAR 头校验失败");
    Ok(())
}

fn parse_pax_headers(data: &[u8]) -> (Option<String>, Option<u64>) {
    let mut path = None;
    let mut size = None;
    let mut offset = 0;
    while offset < data.len() {
        let Some(sp) = data[offset..].iter().position(|&b| b == b' ') else {
            break;
        };
        let Ok(len_str) = std::str::from_utf8(&data[offset..offset + sp]) else {
            break;
        };
        let Ok(rec_len) = len_str.parse::<usize>() else {
            break;
        };
        if rec_len == 0 || offset + rec_len > data.len() {
            break;
        }
        let rec = &data[offset + sp + 1..offset + rec_len];
        let rec = rec.strip_suffix(b"\n").unwrap_or(rec);
        if let Some(val) = rec.strip_prefix(b"path=")
            && let Ok(s) = std::str::from_utf8(val)
        {
            path = Some(s.to_owned());
        } else if let Some(val) = rec.strip_prefix(b"size=")
            && let Ok(s) = std::str::from_utf8(val)
            && let Ok(n) = s.parse::<u64>()
        {
            size = Some(n);
        }
        offset += rec_len;
    }
    (path, size)
}

fn extract_tar_bundles(
    reader: &mut impl Read,
    cache: &Path,
    missing: &mut HashMap<String, Vec<&Bundle>>,
    stop: &AtomicBool,
    on_group_done: impl Fn(usize),
) -> Result<()> {
    let mut name_to_md5: HashMap<String, String> = HashMap::new();
    for (md5, group) in missing.iter() {
        for bundle in group {
            name_to_md5.insert(bundle.name.clone(), md5.clone());
        }
    }
    let mut extracted: HashSet<String> = HashSet::new();
    let mut next_long_name: Option<String> = None;
    let mut next_pax_size: Option<u64> = None;
    let mut header = [0u8; 512];

    loop {
        ensure!(!stop.load(Ordering::Relaxed), "下载已暂停");
        let mut filled = 0;
        while filled < 512 {
            let n = reader.read(&mut header[filled..])?;
            if n == 0 {
                if filled == 0 {
                    return Ok(());
                }
                bail!("全量包 TAR 头不完整");
            }
            filled += n;
        }
        if header.iter().all(|&b| b == 0) {
            return Ok(());
        }
        verify_tar_checksum(&header)?;

        let typeflag = header[156];
        let raw_size = read_tar_size(&header[124..136])?;
        let size = next_pax_size.take().unwrap_or(raw_size);
        let pad = (512 - (size % 512)) % 512;

        if typeflag == b'L' {
            ensure!(size <= 65536, "TAR 长文件名过长");
            let mut buf = vec![0u8; size as usize];
            reader.read_exact(&mut buf)?;
            skip_exact(reader, pad, stop)?;
            let end = buf.iter().position(|&b| b == 0).unwrap_or(buf.len());
            next_long_name = Some(String::from_utf8(buf[..end].to_vec())?);
            continue;
        }
        if typeflag == b'x' {
            ensure!(size <= 65536, "TAR PAX 头过大");
            let mut buf = vec![0u8; size as usize];
            reader.read_exact(&mut buf)?;
            skip_exact(reader, pad, stop)?;
            let (pax_path, pax_size) = parse_pax_headers(&buf);
            if pax_path.is_some() {
                next_long_name = pax_path;
            }
            next_pax_size = pax_size;
            continue;
        }

        let entry_path = if let Some(long_name) = next_long_name.take() {
            long_name
        } else {
            let name_end = header[0..100].iter().position(|&b| b == 0).unwrap_or(100);
            let name = std::str::from_utf8(&header[..name_end])?;
            let prefix = if &header[257..262] == b"ustar" {
                let p_end = header[345..500].iter().position(|&b| b == 0).unwrap_or(155);
                std::str::from_utf8(&header[345..345 + p_end])?
            } else {
                ""
            };
            if prefix.is_empty() {
                name.to_owned()
            } else {
                format!("{prefix}/{name}")
            }
        };

        let rel = entry_path.strip_prefix("./").unwrap_or(&entry_path);
        let target_md5 = if matches!(typeflag, 0 | b'0') {
            rel.strip_prefix(ARCHIVE_PREFIX)
                .and_then(|file_name| name_to_md5.get(file_name))
                .filter(|md5| !extracted.contains(md5.as_str()))
                .cloned()
        } else {
            None
        };

        if let Some(md5) = target_md5
            && let Some(group) = missing.get(&md5)
        {
            let bundle = group[0];
            ensure!(size == bundle.size, "全量包内 {} 大小不符", bundle.name);
            save(
                reader.by_ref().take(size),
                cache,
                bundle,
                None,
                stop,
                |_| {},
            )?;
            skip_exact(reader, pad, stop)?;
            extracted.insert(md5.clone());
            if let Some(done_group) = missing.remove(&md5) {
                on_group_done(done_group.len());
            }
        } else {
            skip_exact(reader, size + pad, stop)?;
        }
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
    use flate2::{Compression, write::GzEncoder};
    use std::net::TcpListener;

    fn tar_gz(entries: &[(&str, &[u8])]) -> Vec<u8> {
        let mut tar = Vec::new();
        for (name, body) in entries {
            let mut header = [0u8; 512];
            header[..name.len()].copy_from_slice(name.as_bytes());
            header[100..108].copy_from_slice(b"0000644\0");
            header[108..116].copy_from_slice(b"0000000\0");
            header[116..124].copy_from_slice(b"0000000\0");
            let size_oct = format!("{:011o}\0", body.len());
            header[124..136].copy_from_slice(size_oct.as_bytes());
            header[136..148].copy_from_slice(b"00000000000\0");
            header[148..156].fill(b' ');
            header[156] = b'0';
            header[257..263].copy_from_slice(b"ustar\0");
            header[263..265].copy_from_slice(b"00");
            let sum: u64 = header.iter().map(|&b| u64::from(b)).sum();
            let cksum = format!("{sum:06o}\0 ");
            header[148..156].copy_from_slice(cksum.as_bytes());
            tar.extend_from_slice(&header);
            tar.extend_from_slice(body);
            let pad = (512 - (body.len() % 512)) % 512;
            tar.resize(tar.len() + pad, 0);
        }
        tar.resize(tar.len() + 1024, 0);
        let mut gz = GzEncoder::new(Vec::new(), Compression::default());
        gz.write_all(&tar).unwrap();
        gz.finish().unwrap()
    }

    fn spawn_server(
        routes: HashMap<String, (u16, Vec<u8>)>,
    ) -> (String, ArcRequests, thread::JoinHandle<()>) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let hits: ArcRequests = std::sync::Arc::new(Mutex::new(Vec::new()));
        let hits_bg = hits.clone();
        let handle = thread::spawn(move || {
            for stream in listener.incoming().flatten() {
                let mut stream = stream;
                let mut buf = [0u8; 4096];
                let Ok(n) = stream.read(&mut buf) else {
                    break;
                };
                if n == 0 {
                    continue;
                }
                let req = String::from_utf8_lossy(&buf[..n]);
                let path = req
                    .lines()
                    .next()
                    .and_then(|l| l.split_whitespace().nth(1))
                    .unwrap_or("")
                    .to_owned();
                if path == "/__shutdown" {
                    let _ = stream.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n");
                    break;
                }
                hits_bg.lock().unwrap().push(path.clone());
                let (code, body) = routes
                    .get(&path)
                    .cloned()
                    .unwrap_or((404, b"not found".to_vec()));
                let head = format!(
                    "HTTP/1.1 {code} OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                    body.len()
                );
                let _ = stream.write_all(head.as_bytes());
                let _ = stream.write_all(&body);
            }
        });
        (format!("http://{addr}"), hits, handle)
    }

    type ArcRequests = std::sync::Arc<Mutex<Vec<String>>>;

    fn shutdown_server(base: &str, handle: thread::JoinHandle<()>) {
        let _ = Client::new().get(format!("{base}/__shutdown")).send();
        let _ = handle.join();
    }

    #[test]
    fn downloads_full_archive_when_missing_exceeds_half() -> Result<()> {
        let temp = tempfile::tempdir()?;
        let root = temp.path().join("game");
        let cache = temp.path().join("cache");
        std::fs::create_dir_all(&root)?;
        std::fs::create_dir_all(&cache)?;

        let a = b"aaaa"; // 4 bytes (already cached -> 4/10 = 40%, missing 6/10 = 60% > 50%)
        let b = b"bbbbbb"; // 6 bytes (missing)
        let md5_a = format!("{:x}", Md5::digest(a));
        let md5_b = format!("{:x}", Md5::digest(b));
        std::fs::write(cache.join(&md5_a), a)?;

        let patch = Patch {
            release: "202612231200".into(),
            cn: 123,
            client: "2.0".into(),
            files: vec![
                Bundle {
                    name: "a.unity3d".into(),
                    md5: md5_a.clone(),
                    size: a.len() as u64,
                },
                Bundle {
                    name: "b.unity3d".into(),
                    md5: md5_b.clone(),
                    size: b.len() as u64,
                },
            ],
        };

        let archive = tar_gz(&[
            ("patch/win/ss_win.mani", b"$RES_VER:202612231200\n"),
            ("patch/win/a.unity3d", a),
            ("patch/win/b.unity3d", b),
        ]);
        let sha = format!("{:x}  {ARCHIVE_NAME}\n", Sha256::digest(&archive));
        let mut routes = HashMap::new();
        routes.insert(
            format!("/repo/-/releases/download/patch-202612231200/{ARCHIVE_NAME}.sha256"),
            (200, sha.into_bytes()),
        );
        routes.insert(
            format!("/repo/-/releases/download/patch-202612231200/{ARCHIVE_NAME}"),
            (200, archive),
        );
        let (base, hits, handle) = spawn_server(routes);

        let stop = AtomicBool::new(false);
        let dl = Downloader::build(format!("{base}/repo"), false, &stop, &|_| {})?;
        let last_progress = AtomicUsize::new(0);
        dl.prepare(&root, &cache, &patch, |n| {
            last_progress.store(n, Ordering::Relaxed);
        })?;
        shutdown_server(&base, handle);

        assert_eq!(last_progress.load(Ordering::Relaxed), 2);
        assert!(patch.files[1].matches(&cache.join(&md5_b))?);
        let paths = hits.lock().unwrap();
        assert_eq!(paths.len(), 2);
        assert!(paths[0].ends_with(".sha256"));
        assert!(paths[1].ends_with(ARCHIVE_NAME));
        Ok(())
    }

    #[test]
    fn uses_per_file_when_missing_is_at_most_half_and_falls_back_on_archive_404() -> Result<()> {
        let temp = tempfile::tempdir()?;
        let root = temp.path().join("game");
        let cache = temp.path().join("cache");
        std::fs::create_dir_all(&root)?;
        std::fs::create_dir_all(&cache)?;

        let a = b"aaaaa"; // 5 bytes (cached -> 50% missing -> per-file!)
        let b = b"bbbbb"; // 5 bytes (missing)
        let md5_a = format!("{:x}", Md5::digest(a));
        let md5_b = format!("{:x}", Md5::digest(b));
        std::fs::write(cache.join(&md5_a), a)?;

        let patch = Patch {
            release: "202612231200".into(),
            cn: 123,
            client: "2.0".into(),
            files: vec![
                Bundle {
                    name: "a.unity3d".into(),
                    md5: md5_a.clone(),
                    size: a.len() as u64,
                },
                Bundle {
                    name: "b.unity3d".into(),
                    md5: md5_b.clone(),
                    size: b.len() as u64,
                },
            ],
        };

        let mut routes = HashMap::new();
        routes.insert(
            "/repo/-/git/raw/patch/win/b.unity3d".into(),
            (200, b.to_vec()),
        );
        routes.insert(
            "/repo/-/git/raw/patch/win/a.unity3d".into(),
            (200, a.to_vec()),
        );
        let (base, hits, handle) = spawn_server(routes);

        let stop = AtomicBool::new(false);
        let dl = Downloader::build(format!("{base}/repo"), false, &stop, &|_| {})?;
        dl.prepare(&root, &cache, &patch, |_| {})?;
        assert!(patch.files[1].matches(&cache.join(&md5_b))?);
        assert_eq!(
            *hits.lock().unwrap(),
            vec!["/repo/-/git/raw/patch/win/b.unity3d".to_owned()]
        );

        // Now remove both files (100% missing) with archive returning 404 -> falls back cleanly.
        std::fs::remove_file(cache.join(&md5_a))?;
        std::fs::remove_file(cache.join(&md5_b))?;
        hits.lock().unwrap().clear();
        dl.prepare(&root, &cache, &patch, |_| {})?;
        shutdown_server(&base, handle);

        assert!(patch.files[0].matches(&cache.join(&md5_a))?);
        assert!(patch.files[1].matches(&cache.join(&md5_b))?);
        let paths = hits.lock().unwrap();
        assert!(paths.iter().any(|p| p.ends_with(".sha256")));
        assert!(paths.iter().any(|p| p.ends_with("/win/a.unity3d")));
        assert!(paths.iter().any(|p| p.ends_with("/win/b.unity3d")));
        Ok(())
    }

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
