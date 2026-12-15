import test from "node:test";
import assert from "node:assert/strict";
import worker, { PatchCheckScheduler } from "../src/index.js";

const minute = 60_000;

function fixture(t) {
  let now = Date.UTC(2026, 11, 15);
  t.mock.method(Date, "now", () => now);
  t.mock.method(console, "log", () => {});
  t.mock.method(console, "error", () => {});
  const request = t.mock.method(globalThis, "fetch", async () => Response.json({ workflow_run_id: 42 }));
  const storage = {
    alarm: null,
    getAlarm() { return this.alarm; },
    setAlarm(at) { this.alarm = at; },
    get(key) { return this[key]; },
    put(key, value) { this[key] = value; },
  };
  const env = {
    PATCH_CHECK_TOKEN: "dispatch-secret",
    GITHUB_TOKEN: "read-only",
    GITHUB_REPO: "owner/repo",
    GITHUB_WORKFLOW: "build-patch.yml",
    PATCH_CHECK_SCHEDULER: {
      idFromName(name) { assert.equal(name, "patch-check"); return name; },
      get() { return new PatchCheckScheduler({ storage }, env); },
    },
  };
  return {
    request, storage, env,
    tick: () => worker.scheduled({}, env),
    delay: () => (storage.alarm - now) / minute,
    async fire() {
      assert.ok(storage.alarm >= now);
      now = storage.alarm;
      storage.alarm = null;
      // Simulate eviction between deliveries.
      await new PatchCheckScheduler({ storage }, env).alarm();
    },
  };
}

test("cron bootstraps one alarm and restores its deadline without dispatching", async (t) => {
  const f = fixture(t);
  await f.tick();
  assert.equal(f.delay(), 0);
  await f.fire();
  assert.equal(f.delay(), 2);
  await f.tick();
  f.storage.alarm = null;
  await f.tick();
  assert.equal(f.delay(), 2);
  await new PatchCheckScheduler({ storage: f.storage }, f.env).alarm();
  assert.equal(f.request.mock.callCount(), 1);
  const [url, init] = f.request.mock.calls[0].arguments;
  assert.equal(url, "https://api.github.com/repos/owner/repo/actions/workflows/check-patch-updates.yml/dispatches");
  assert.equal(init.method, "POST");
  assert.equal(init.headers.Authorization, "Bearer dispatch-secret");
  assert.equal(init.redirect, "manual");
  assert.deepEqual(JSON.parse(init.body), { ref: "master" });
});

for (const [random, minutes] of [[0, 61], [0.99999, 95]]) {
  test(`wait for successful completion, then arm for ${minutes} minutes`, async (t) => {
    const f = fixture(t);
    t.mock.method(Math, "random", () => random);
    await f.tick();
    await f.fire();
    for (const status of ["queued", "in_progress", "completed"]) {
      f.request.mock.mockImplementationOnce(async () => Response.json({ status, conclusion: "success" }));
      assert.equal(f.delay(), 2);
      await f.fire();
      const [url, init] = f.request.mock.calls.at(-1).arguments;
      assert.equal(url, "https://api.github.com/repos/owner/repo/actions/runs/42");
      assert.equal(init.method, "GET");
    }
    assert.equal(f.delay(), minutes);
    await f.tick();
    assert.equal(f.delay(), minutes);
    await f.fire();
    assert.equal(f.request.mock.calls.at(-1).arguments[1].method, "POST");
  });
}

test("retry dispatch failures and retain the pending run on transient poll errors", async (t) => {
  const f = fixture(t);
  await f.tick();
  f.request.mock.mockImplementationOnce(async () => new Response(null, { status: 503 }));
  await f.fire();
  assert.equal(f.delay(), 5);
  await f.fire();
  f.request.mock.mockImplementationOnce(async () => { throw new Error("timeout"); });
  await f.fire();
  assert.equal(f.delay(), 5);
  assert.equal(f.storage.next.runId, 42);
});

for (const conclusion of ["failure", "cancelled", "missing"]) {
  test(`retry a ${conclusion} run in five minutes`, async (t) => {
    const f = fixture(t);
    await f.tick();
    await f.fire();
    f.request.mock.mockImplementationOnce(async () => conclusion === "missing"
      ? new Response(null, { status: 404 })
      : Response.json({ status: "completed", conclusion }));
    await f.fire();
    assert.equal(f.delay(), 5);
    await f.fire();
    assert.equal(f.request.mock.calls.at(-1).arguments[1].method, "POST");
  });
}

test("no token fallback or public scheduler endpoint", async (t) => {
  const f = fixture(t);
  delete f.env.PATCH_CHECK_TOKEN;
  await assert.rejects(f.tick(), /PATCH_CHECK_TOKEN/);
  const response = await worker.fetch(new Request("https://example.com/ensure-alarm"), f.env);
  assert.equal(response.status, 404);
  assert.equal(f.request.mock.callCount(), 0);
});
