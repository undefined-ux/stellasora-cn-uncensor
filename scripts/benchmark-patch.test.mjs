import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { createHash } from 'node:crypto';
import { once } from 'node:events';
import { createServer } from 'node:http';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';

const cli = fileURLToPath(new URL('./benchmark-patch.mjs', import.meta.url));
const data = Buffer.alloc(128 * 1024, 7);
const md5 = createHash('md5').update(data).digest('hex');
const rows = Array.from({ length: 10 }, (_, i) => [i + '.unity3d', md5, data.length, 0, ''].join('|'));
const manifest = ['$RES_VER:1', '$CLIENT_VER:2.0.0', ...rows].join('\r\n');

async function run(t, root, handler, ...args) {
  const server = createServer((req, res) => handler(req.url, res));
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => server.close());
  const url = 'http://127.0.0.1:' + server.address().port + root;
  return promisify(execFile)(process.execPath, [cli, '--patchResServerUrl', url, ...args], { timeout: 10000 });
}

test('requires the patch server URL instead of contacting a default server', async () => {
  await assert.rejects(promisify(execFile)(process.execPath, [cli]), error => {
    assert.equal(error.code, 1);
    assert.match(error.stderr, /缺少 --patchResServerUrl/);
    return true;
  });
});

test('no successful downloads produces a partial report and nonzero exit', async t => {
  await assert.rejects(run(t, '/patch', (path, res) => {
    if (path.endsWith('.mani')) return res.end(manifest);
    res.writeHead(503).end();
  }, '--limit', '1'), error => {
    assert.equal(error.code, 1);
    assert.match(error.stdout, /成功 0\/1，失败 1，未开始 0，错误 4/);
    assert.match(error.stdout, /单个文件平均用时 无成功文件/);
    assert.doesNotMatch(error.stdout, /NaN|Infinity/);
    assert.match(error.stderr, /下载未完成/);
    return true;
  });
});

for (const root of ['/patch', '/r2/patch']) {
  test(root + ' uses the original base and caps concurrent transfers at six', async t => {
    const pending = new Set();
    const sockets = new Set();
    const paths = [];
    let peak = 0;
    const result = await run(t, root + '/', (path, res) => {
      if (path.startsWith('/origin/')) path = path.slice('/origin'.length);
      else if (root === '/patch') return res.writeHead(302, { location: '/origin' + path }).end();
      if (path === root + '/and/ss_and.mani') return res.end(manifest);
      paths.push(path);
      if (paths.length <= 6) sockets.add(res.socket);
      pending.add(res);
      peak = Math.max(peak, pending.size);
      if (paths.length < 6) return;
      for (const response of pending) response.end(data);
      pending.clear();
    }, '--platform', 'and', '--limit', '8');
    assert.equal(peak, 6);
    assert.equal(sockets.size, 6);
    assert.match(result.stderr, /传输模式 http1/);
    assert.deepEqual(paths.sort(), rows.slice(0, 8).map(row => root + '/and/' + row.split('|')[0]));
    assert.match(result.stdout, /成功 8\/8，失败 0，未开始 0，错误 0，接收 1\.000 MiB/);
    for (const label of ['单个文件平均用时', '下载均速', '最大下载速度', '最小下载速度', '总用时']) {
      assert.match(result.stdout, new RegExp(label + ' [0-9]+[.][0-9]+ '));
    }
  });
}

test('fetch remains available for comparison with the same redirect and validation rules', async t => {
  const { stdout, stderr } = await run(t, '/patch', (path, res) => {
    if (path.endsWith('.mani')) return res.end(manifest);
    if (path === '/patch/win/0.unity3d') return res.writeHead(302, { location: '/content' }).end();
    if (path === '/content') return res.end(data);
    res.writeHead(404).end();
  }, '--limit', '1', '--transport', 'fetch');
  assert.match(stderr, /传输模式 fetch/);
  assert.match(stdout, /成功 1\/1，失败 0，未开始 0，错误 0，接收 0\.125 MiB/);
});

test('three shared retries recover from HTTP, size and MD5 failures', async t => {
  const attempted = new Set();
  const result = await run(t, '/patch', (path, res) => {
    if (path === '/patch/ios/ss_ios.mani') return res.end(manifest);
    if (attempted.has(path)) return res.end(data);
    attempted.add(path);
    if (path.endsWith('/0.unity3d')) return res.writeHead(503).end();
    if (path.endsWith('/1.unity3d')) return res.end('short');
    res.end(Buffer.alloc(data.length));
  }, '--platform', 'ios', '--limit', '3');
  assert.match(result.stderr, /HTTP 503/);
  assert.match(result.stderr, /大小不符/);
  assert.match(result.stderr, /MD5 不符/);
  assert.match(result.stdout, /成功 3\/3，失败 0，未开始 0，错误 3/);
});

test('fourth error stops new assignments but lets in-flight downloads finish', async t => {
  const held = [];
  let attempts = 0;
  await assert.rejects(run(t, '/patch', (path, res) => {
    if (path === '/patch/win/ss_win.mani') return res.end(manifest);
    if (path === '/patch/win/0.unity3d') {
      attempts++;
      res.writeHead(503).end();
    } else {
      held.push(res);
    }
    if (attempts === 4 && held.length === 5) {
      setTimeout(() => held.forEach(response => response.end(data)), 150);
    }
  }), error => {
    assert.equal(error.code, 1);
    assert.equal(attempts, 4);
    assert.equal(held.length, 5);
    assert.match(error.stdout, /成功 5\/10，失败 1，未开始 4，错误 4/);
    return true;
  });
});

test('speed samples include idle seconds and ignore the final partial second', async t => {
  const { stdout } = await run(t, '/patch', (path, res) => {
    if (path.endsWith('.mani')) return res.end(manifest);
    res.write(data.subarray(0, data.length / 2));
    setTimeout(() => res.end(data.subarray(data.length / 2)), 2200);
  }, '--limit', '1');
  const maximum = Number(stdout.match(/最大下载速度 ([\d.]+)/)[1]);
  const average = Number(stdout.match(/下载均速 ([\d.]+)/)[1]);
  const elapsed = Number(stdout.match(/资源下载 ([\d.]+)/)[1]);
  assert.ok(maximum > 0);
  assert.match(stdout, /最小下载速度 0\.000 MiB\/s/);
  assert.ok(Math.abs(average - 0.125 / elapsed) < 0.001);
});
