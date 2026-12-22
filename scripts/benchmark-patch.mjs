// Node.js 20+. Run with --help for usage.
import { createHash } from 'node:crypto';
import http from 'node:http';
import https from 'node:https';
import { text } from 'node:stream/consumers';
import { parseArgs } from 'node:util';

const CONCURRENCY = 6;
const MAX_RETRIES = 3;
const MiB = 1024 ** 2;
const usage = `用法
  node scripts/benchmark-patch.mjs --patchResServerUrl <URL> [--platform win|and|ios] [--limit N] [--timeout N] [--transport http1|fetch]

  --patchResServerUrl  必填，游戏配置中的补丁根地址，包含 /patch 或 /r2/patch
  --platform           默认 win
  --limit              仅下载清单前 N 个文件，默认全部
  --timeout            单次请求超时秒数，默认 60
  --transport          默认 http1，最多 6 条并行 HTTP/1.1 连接。fetch 使用 Node 默认协议，可能共用一条 HTTP/2 连接

最多 6 并发，资源共用 3 次重试。仅流式校验，不写入游戏目录。
单个文件平均用时统计成功文件从首次请求到校验完成的耗时，包含重试。总用时包含清单请求。
下载均速按资源响应体总字节数（含重试）除以资源阶段耗时计算。
最高和最低速度按 1 秒采样，忽略不足一秒的尾段，整轮不足一秒时使用均速。`;

function positiveInt(value, name) {
  if (!/^[1-9]\d*$/.test(value) || !Number.isSafeInteger(Number(value))) {
    throw new Error('--' + name + ' 必须是正整数');
  }
  return Number(value);
}

function readOptions() {
  const { values } = parseArgs({ options: {
    patchResServerUrl: { type: 'string' },
    platform: { type: 'string', default: 'win' },
    limit: { type: 'string' },
    timeout: { type: 'string', default: '60' },
    transport: { type: 'string', default: 'http1' },
    help: { type: 'boolean', short: 'h' },
  } });
  if (values.help) return null;
  if (!values.patchResServerUrl) throw new Error('缺少 --patchResServerUrl\n' + usage);
  if (!URL.canParse(values.patchResServerUrl)) throw new Error('--patchResServerUrl 地址无效');
  const base = new URL(values.patchResServerUrl);
  if (!['http:', 'https:'].includes(base.protocol) || base.search || base.hash || base.username || base.password) {
    throw new Error('--patchResServerUrl 需要不带查询参数、片段或凭据的 HTTP(S) 根地址');
  }
  if (!['win', 'and', 'ios'].includes(values.platform)) throw new Error('--platform 仅支持 win、and、ios');
  if (!['http1', 'fetch'].includes(values.transport)) throw new Error('--transport 仅支持 http1、fetch');
  base.pathname = base.pathname.replace(/\/+$/, '') + '/' + values.platform + '/';
  const timeout = positiveInt(values.timeout, 'timeout') * 1000;
  if (timeout > 2147483647) throw new Error('--timeout 超出范围');
  const limit = values.limit === undefined ? Infinity : positiveInt(values.limit, 'limit');
  return { base, platform: values.platform, timeout, limit, transport: values.transport };
}

function parseManifest(text) {
  const files = [];
  const seen = new Set();
  for (const line of text.split(/\r?\n/)) {
    if (!line.trim() || /^[#$]/.test(line)) continue;
    const [name, md5, size] = line.split('|');
    if (!/^[A-Za-z0-9._-]+\.unity3d$/.test(name) || name.includes('..') ||
        !/^[a-f0-9]{32}$/i.test(md5) || !/^\d+$/.test(size) || !Number.isSafeInteger(Number(size)) ||
        seen.has(name.toLowerCase())) {
      throw new Error('清单条目无效或重复，第 ' + (files.length + 1) + ' 个文件');
    }
    seen.add(name.toLowerCase());
    files.push({ name, md5: md5.toLowerCase(), size: Number(size) });
  }
  if (!files.length) throw new Error('补丁清单为空');
  return files;
}

async function request(url, { timeout, transport }) {
  const options = { signal: AbortSignal.timeout(timeout), headers: { 'accept-encoding': 'identity' } };
  if (transport === 'fetch') {
    const response = await fetch(url, options);
    if (response.status === 200) return response.body;
    await response.body?.cancel();
    throw new Error('HTTP ' + response.status);
  }

  // HTTP/1.1 uses a separate socket for each active transfer. Node 20+
  // reuses idle sockets via the global agents. One timeout covers all hops.
  for (let redirects = 0; ; redirects++) {
    const client = url.protocol === 'https:' ? https : http;
    const response = await new Promise((resolve, reject) => {
      client.get(url, options, resolve).once('error', reject);
    });
    const status = response.statusCode;
    if (status === 200) return response;
    const location = response.headers.location;
    if (response.headers['content-length'] === '0') response.resume();
    else response.destroy();
    if (!location || ![301, 302, 303, 307, 308].includes(status)) throw new Error('HTTP ' + status);
    if (redirects >= 20) throw new Error('重定向过多');
    url = new URL(location, url);
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) {
      throw new Error('无效的重定向地址');
    }
  }
}

async function download(file, options, stats) {
  const body = await request(new URL(file.name, options.base), options);
  const hash = createHash('md5');
  let size = 0;
  for await (const chunk of body) {
    stats.bytes += chunk.length;
    size += chunk.length;
    if (size > file.size) throw new Error('响应超过清单大小');
    hash.update(chunk);
  }
  if (size !== file.size) throw new Error('大小不符 ' + size + '/' + file.size);
  if (hash.digest('hex') !== file.md5) throw new Error('MD5 不符');
}

function describe(error) {
  return error.cause?.code || error.cause?.message || error.message;
}

const speed = bytesPerSecond => (bytesPerSecond / MiB).toFixed(3) + ' MiB/s';
const seconds = ms => (ms / 1000).toFixed(3) + ' s';

async function benchmark(files, options, start) {
  const stats = { bytes: 0, completed: 0, fileMs: 0, errors: 0, failed: 0 };
  let next = 0;
  async function worker() {
    while (!stats.failed && next < files.length) {
      const file = files[next++];
      const fileStart = performance.now();
      for (;;) {
        try {
          await download(file, options, stats);
          stats.fileMs += performance.now() - fileStart;
          stats.completed++;
          break;
        } catch (error) {
          // The first three failures share a retry budget across all workers.
          stats.errors++;
          const retry = stats.errors <= MAX_RETRIES;
          const action = retry ? '重试 ' + stats.errors + '/' + MAX_RETRIES : '停止分派';
          console.error(file.name, describe(error), action);
          if (!retry) {
            stats.failed++;
            return; // Let requests already in flight finish.
          }
        }
      }
    }
  }

  const downloadStart = performance.now();
  let last = downloadStart, previousBytes = 0, min = Infinity, max = 0;
  const timer = setInterval(() => {
    const now = performance.now();
    const rate = (stats.bytes - previousBytes) * 1000 / (now - last);
    last = now;
    previousBytes = stats.bytes;
    min = Math.min(min, rate);
    max = Math.max(max, rate);
    console.error('进度', stats.completed + '/' + files.length, speed(rate));
  }, 1000);
  try {
    await Promise.all(Array.from({ length: Math.min(CONCURRENCY, files.length) }, worker));
  } finally {
    clearInterval(timer);
  }

  const end = performance.now();
  const average = stats.bytes * 1000 / (end - downloadStart);
  console.log('成功 %d/%d，失败 %d，未开始 %d，错误 %d，接收 %s MiB',
    stats.completed, files.length, stats.failed, files.length - next, stats.errors, (stats.bytes / MiB).toFixed(3));
  console.log('单个文件平均用时', stats.completed ? seconds(stats.fileMs / stats.completed) : '无成功文件');
  console.log('下载均速', speed(average));
  console.log('最大下载速度', speed(min === Infinity ? average : max));
  console.log('最小下载速度', speed(min === Infinity ? average : min));
  console.log('总用时', seconds(end - start), '（其中资源下载 ' + seconds(end - downloadStart) + '）');
  if (stats.failed) {
    console.error('下载未完成，以上仅统计本轮已发生的传输。');
    process.exitCode = 1;
  }
}

async function main() {
  const options = readOptions();
  if (!options) return console.log(usage);
  const url = new URL('ss_' + options.platform + '.mani', options.base);
  console.error('清单', url.href, '传输模式', options.transport);
  const start = performance.now();
  const body = await request(url, options);
  const files = parseManifest(await text(body)).slice(0, options.limit);
  console.error('文件 %d，共 %s MiB，并发上限 %d，共享重试 %d 次',
    files.length, (files.reduce((sum, file) => sum + file.size, 0) / MiB).toFixed(3), CONCURRENCY, MAX_RETRIES);
  await benchmark(files, options, start);
}

main().catch(error => {
  console.error('测速失败', describe(error));
  process.exitCode = 1;
});
