import test from "node:test";
import assert from "node:assert/strict";
import { handleRequest } from "../src/index.js";

const digest = "a".repeat(64);
const prefix = "stella-patch/v1/";
const version = "202612150835";
const files = Object.fromEntries(["win", "and", "ios"].flatMap(code =>
  [`ss_${code}.mani`, "icon-0.unity3d"].map(name => [`${code}/${name}`, { sha256: digest, size: 6 }])
));

function fixture(routePrefix = "/patch/") {
  const reads = [];
  const bucket = {
    async get(key, options) {
      reads.push(key);
      if (key === prefix + "current.json") return Response.json({ version, files });
      assert.equal(key, prefix + "blobs/" + digest);
      const { offset, length } = options.range || { offset: 0, length: 6 };
      return { size: 6, body: new Response("abcdef".slice(offset, offset + length)).body };
    },
  };
  const get = (path, init = {}, ctx) => handleRequest(
    new Request("https://proxy.example.com" + routePrefix + path, init),
    { PATCH_BUCKET: bucket }, () => assert.fail("unexpected CNB request"), ctx,
  );
  return { reads, bucket, get };
}

for (const routePrefix of ["/patch/", "/r2/patch/"]) {
  test(`R2 (${routePrefix}) uses game platform codes, serves manifests without redirection and ignores query strings`, async () => {
    const { get } = fixture(routePrefix);
    for (const code of ["win", "and", "ios"]) {
      const res = await get(`${code}/ss_${code}.mani?t=123`);
      assert.equal(res.status, 200);
      assert.equal(res.headers.get("X-Patch-Version"), version);
      assert.equal(res.headers.get("Cache-Control"), "no-store");
      assert.equal(await res.text(), "abcdef");
    }
    assert.equal((await get("android/ss_and.mani")).status, 404);
    assert.equal((await get("win/unknown.unity3d")).status, 404);
    assert.equal((await get("win/%2Fsecret")).status, 404);
    assert.equal((await get("win/icon-0.unity3d", { method: "PUT" })).status, 405);
  });
}

test("R2 handles HEAD, resumed GET, suffixes, unsatisfiable ranges and validators", async () => {
  const { get, reads } = fixture();
  const path = "and/icon-0.unity3d";
  const head = await get(path, { method: "HEAD" });
  assert.equal(head.body, null);
  assert.equal(head.headers.get("Content-Length"), "6");
  assert.equal(head.headers.get("Accept-Ranges"), "bytes");
  const etag = head.headers.get("ETag");
  assert.equal((await get(path, { headers: { "If-None-Match": etag } })).status, 304);
  const invalid = await get(path, { headers: { Range: "bytes=6-" } });
  assert.equal(invalid.status, 416);
  assert.equal(invalid.headers.get("Content-Range"), "bytes */6");
  assert.ok(reads.every(key => key === prefix + "current.json"));
  for (const [range, body, bounds] of [
    ["2-3", "cd", "2-3"], ["1-", "bcdef", "1-5"], ["-2", "ef", "4-5"], ["4-20", "ef", "4-5"],
  ]) {
    const res = await get(path, { headers: { Range: "bytes=" + range, "If-Range": etag } });
    assert.equal(res.status, 206);
    assert.equal(res.headers.get("Content-Range"), "bytes " + bounds + "/6");
    assert.equal(res.headers.get("Content-Length"), String(body.length));
    assert.equal(await res.text(), body);
  }
  const stale = await get(path, { headers: { Range: "bytes=4-", "If-Range": '"old"' } });
  assert.equal(stale.status, 200);
  assert.equal(await stale.text(), "abcdef");
});

test("unpublished or broken R2 snapshots fail closed without falling back to CNB", async () => {
  const { get, bucket } = fixture();
  const original = bucket.get;
  bucket.get = async () => null;
  assert.equal((await get("ios/ss_ios.mani")).status, 503);
  bucket.get = key => key.endsWith("current.json") ? original(key) : null;
  assert.equal((await get("win/icon-0.unity3d")).status, 503);
});

test("cache keys use immutable content hashes and partial responses are never stored", async t => {
  const { get, reads } = fixture();
  const stored = new Map();
  const pending = [];
  const ctx = { waitUntil: promise => pending.push(promise) };
  const previous = globalThis.caches;
  globalThis.caches = { default: {
    async match(request) { return stored.get(request.url)?.clone(); },
    async put(key, response) { stored.set(key, response); },
  } };
  t.after(() => { globalThis.caches = previous; });
  const path = "win/icon-0.unity3d";
  await get(path, { headers: { Range: "bytes=0-1" } }, ctx);
  assert.equal(stored.size, 0);
  assert.equal(await (await get(path, {}, ctx)).text(), "abcdef");
  await Promise.all(pending);
  assert.deepEqual([...stored.keys()], ["https://proxy.example.com/_r2_cache/" + digest]);
  const hit = await get(path + "?t=5", {}, ctx);
  assert.equal(await hit.text(), "abcdef");
  assert.equal(hit.headers.get("Cache-Control"), "no-cache, no-transform");
  const r2AliasHit = await handleRequest(
    new Request("https://proxy.example.com/r2/patch/" + path),
    { PATCH_BUCKET: { get: key => key === prefix + "current.json" ? Response.json({ version, files }) : assert.fail("expected cache hit") } },
    () => assert.fail("unexpected CNB request"),
    ctx,
  );
  assert.equal(await r2AliasHit.text(), "abcdef");
  assert.equal(reads.filter(key => key.includes("/blobs/")).length, 2);
});
