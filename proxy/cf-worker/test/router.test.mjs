import assert from "node:assert/strict";
import { afterEach, beforeEach, describe, it } from "node:test";

import { folderIndexShard, handleRequest, parseResourcePath, resetCachesForTest } from "../src/index.ts";

function makeFakeR2Bucket(store) {
  return {
    async head(key) {
      const data = store.get(key);
      if (!data) return null;
      return { size: data.byteLength };
    },
    async get(key, options) {
      const data = store.get(key);
      if (!data) return null;
      const slice =
        options && options.range
          ? data.subarray(options.range.offset, options.range.offset + options.range.length)
          : data;
      return {
        size: data.byteLength,
        body: new ReadableStream({
          start(controller) {
            controller.enqueue(slice);
            controller.close();
          },
        }),
        async json() {
          return JSON.parse(new TextDecoder().decode(data));
        },
      };
    },
  };
}

describe("Zero-CPU Cloudflare Worker Router", () => {
  let suiteOriginalFetch;
  let unexpectedFetches;

  beforeEach(() => {
    suiteOriginalFetch = globalThis.fetch;
    unexpectedFetches = [];
    globalThis.fetch = async (input) => {
      const urlStr = typeof input === "string" ? input : input?.url ?? String(input);
      unexpectedFetches.push(urlStr);
      throw new Error(`Unexpected live network fetch in unit test: ${urlStr}`);
    };
  });

  afterEach(() => {
    globalThis.fetch = suiteOriginalFetch;
    assert.deepEqual(unexpectedFetches, [], "Unit tests must remain offline and never call unmocked fetch()");
  });

  it("parses all supported game CDN request path formats", () => {
    const hash = "73787d6612412a5fcc174839413f276d";
    assert.deepEqual(parseResourcePath(`/res/and/140/${hash}/icon-0.unity3d`), {
      platform: "and",
      filename: "icon-0.unity3d",
      encodedFilename: "icon-0.unity3d",
      cnRelativePath: `/res/and/140/${hash}/icon-0.unity3d`,
      hasFolder: true,
    });
    assert.deepEqual(parseResourcePath(`/and/140/${hash}/ss_and.mani`), {
      platform: "and",
      filename: "ss_and.mani",
      encodedFilename: "ss_and.mani",
      cnRelativePath: `/res/and/140/${hash}/ss_and.mani`,
      hasFolder: true,
    });
    assert.deepEqual(parseResourcePath(`/140/${hash}/other.unity3d`), {
      platform: "and",
      filename: "other.unity3d",
      encodedFilename: "other.unity3d",
      cnRelativePath: `/res/and/140/${hash}/other.unity3d`,
      hasFolder: true,
    });
    assert.deepEqual(parseResourcePath("//and/p_12_u.actor_sd_common.unity3d"), {
      platform: "and",
      filename: "p_12_u.actor_sd_common.unity3d",
      encodedFilename: "p_12_u.actor_sd_common.unity3d",
      cnRelativePath: "/res/and/p_12_u.actor_sd_common.unity3d",
      hasFolder: false,
    });
    assert.deepEqual(parseResourcePath("/and/%E6%98%9F%20%E7%A9%BA.unity3d"), {
      platform: "and",
      filename: "星 空.unity3d",
      encodedFilename: "%E6%98%9F%20%E7%A9%BA.unity3d",
      cnRelativePath: "/res/and/%E6%98%9F%20%E7%A9%BA.unity3d",
      hasFolder: false,
    });
    assert.equal(parseResourcePath("/and/%E0%A4%A"), null);
    assert.equal(parseResourcePath("/and/.."), null);
    assert.equal(parseResourcePath("/and/a%2Fb.unity3d"), null);
    assert.equal(parseResourcePath("/unknown/path/file.bin"), null);
  });

  it("serves pre-rendered full patches from R2 with Range and 302 passthrough", async () => {
    resetCachesForTest();
    const hash = "73787d6612412a5fcc174839413f276d";
    const metaBytes = new Uint8Array([1, 2, 3, 4, 5, 6, 7, 8]);
    const mainManifestBytes = new TextEncoder().encode("$RES_VER:2611261959\nicon-0.unity3d|deadbeef|38|9999|0\n");
    const fullBundleBytes = new TextEncoder().encode("FULL_UNCENSORED_ICON_BUNDLE_0123456789");

    const workerManifest = {
      schema: 1,
      mode: "prerendered-full",
      platform: "and",
      built_at_utc: "2026-12-02T17:00:00Z",
      cn: { gameVersion: "2.1.1", baseResVer: "2610161355", latestResVer: "2611261959", patchCount: 11, totalManifestAssets: 21718 },
      foreign: { region: "intl", gameVersion: "2.1.1", baseResVer: "2610161408", latestResVer: "2611251726", patchCount: 9, totalManifestAssets: 21948 },
      summary: { totalFullAssets: 1, totalFullBytes: fullBundleBytes.byteLength, prerenderedManifests: 1, metaIndexBytes: metaBytes.byteLength },
      manifests: ["ss_and.mani"],
      routes: {
        "icon-0.unity3d": {
          r2Key: "data/full/icon-0.unity3d",
          md5: "deadbeefdeadbeefdeadbeefdeadbeef",
          size: fullBundleBytes.byteLength,
        },
      },
    };

    const store = new Map([
      ["and/worker-manifest.json", new TextEncoder().encode(JSON.stringify(workerManifest))],
      ["and/meta/and.html", metaBytes],
      ["and/manifests/ss_and.mani", mainManifestBytes],
      ["and/data/full/icon-0.unity3d", fullBundleBytes],
    ]);

    const env = { PATCH_BUCKET: makeFakeR2Bucket(store), PASSTHROUGH_MODE: "redirect" };

    const statusResp = await handleRequest(new Request("https://router.example/_router/status"), env);
    assert.equal(statusResp.status, 200);
    const statusJson = await statusResp.json();
    assert.equal(statusJson.ready, true);
    assert.equal(statusJson.assetsSource, "r2://and/worker-manifest.json");
    assert.equal(statusJson.summary.totalFullAssets, 1);

    const metaResp = await handleRequest(new Request("https://router.example/meta/and.html"), env);
    assert.equal(metaResp.status, 200);
    assert.equal(metaResp.headers.get("X-Router-Action"), "r2-prerendered-meta");
    assert.deepEqual(new Uint8Array(await metaResp.arrayBuffer()), metaBytes);

    const rangeResp = await handleRequest(
      new Request(`https://router.example/res/and/140/${hash}/p_3_n.icon-0.unity3d`, {
        headers: { Range: "bytes=0-14" },
      }),
      env,
    );
    assert.equal(rangeResp.status, 206);
    assert.equal(rangeResp.headers.get("X-Router-Action"), "r2-full-patch");
    assert.equal(await rangeResp.text(), "FULL_UNCENSORED");

    const passResp = await handleRequest(
      new Request(`https://router.example/and/140/${hash}/other.unity3d`),
      env,
    );
    assert.equal(passResp.status, 302);
    assert.equal(
      passResp.headers.get("Location"),
      `https://nova-static.yostar.cn/res/and/140/${hash}/other.unity3d`,
    );
  });

  it("serves pre-rendered full patches from GitHub Release origin without R2", async () => {
    resetCachesForTest();
    const hash = "73787d6612412a5fcc174839413f276d";
    const metaBytes = new Uint8Array([9, 8, 7, 6]);
    const mainManifestBytes = new TextEncoder().encode("$RES_VER:2611261959\nicon-0.unity3d|cafe|12|9999|0\n");
    const fullBundleBytes = new TextEncoder().encode("GITHUB_FULL!");

    const metaMd5 = "11111111111111111111111111111111";
    const maniMd5 = "22222222222222222222222222222222";
    const assetMd5 = "cafecafecafecafecafecafecafecafe";
    const rev = "aabbccddeeff";
    const cnPatchFile = "p_12_u.actor_sd_common.unity3d";
    const utf8File = "星 空.unity3d";
    const cnPatchFolder = "152/d8b4bd4ca343ee31aa647228dae28468";
    const utf8Folder = "153/0123456789abcdef0123456789abcdef";
    const cnPatchShardHex = folderIndexShard(cnPatchFile, 32).toString(16).padStart(2, "0");
    const utf8ShardHex = folderIndexShard(utf8File, 32).toString(16).padStart(2, "0");

    const workerManifest = {
      schema: 2,
      mode: "prerendered-full",
      platform: "and",
      built_at_utc: "2026-12-02T18:00:00Z",
      metaMd5,
      metaFile: {
        r2Key: `meta/${metaMd5.slice(0, 12)}--and.html`,
        flatName: `meta--${metaMd5.slice(0, 12)}--and.html`,
        md5: metaMd5,
        size: metaBytes.byteLength,
      },
      cn: { gameVersion: "2.1.1", baseResVer: "2610161355", latestResVer: "2611261959", patchCount: 11, totalManifestAssets: 21718 },
      foreign: { region: "intl", gameVersion: "2.1.1", baseResVer: "2610161408", latestResVer: "2611251726", patchCount: 9, totalManifestAssets: 21948 },
      summary: { totalFullAssets: 1, totalFullBytes: fullBundleBytes.byteLength, prerenderedManifests: 1, metaIndexBytes: metaBytes.byteLength },
      folderIndex: {
        shards: 32,
        hash: "fnv1a32",
        rev,
        totalEntries: 2,
        r2Prefix: "folders",
        flatPrefix: `cn-folders--${rev}--`,
      },
      manifests: ["ss_and.mani"],
      manifestHashes: { "ss_and.mani": maniMd5 },
      manifestFiles: {
        "ss_and.mani": {
          r2Key: `manifests/${maniMd5.slice(0, 12)}--ss_and.mani`,
          flatName: `manifest--${maniMd5.slice(0, 12)}--ss_and.mani`,
          md5: maniMd5,
          size: mainManifestBytes.byteLength,
        },
      },
      routes: {
        "icon-0.unity3d": {
          r2Key: `data/full/${assetMd5.slice(0, 12)}--icon-0.unity3d`,
          flatName: `asset--${assetMd5.slice(0, 12)}--icon-0.unity3d`,
          md5: assetMd5,
          size: fullBundleBytes.byteLength,
        },
      },
    };

    const fetchedUrls = [];
    const originalFetch = globalThis.fetch;
    globalThis.fetch = async (input) => {
      const urlStr = typeof input === "string" ? input : input.url;
      fetchedUrls.push(urlStr);
      const parsedUrl = new URL(urlStr);
      if (parsedUrl.pathname.endsWith("/worker-manifest-v2.json")) {
        return Response.json(workerManifest);
      }
      if (parsedUrl.pathname.endsWith(`/meta--${metaMd5.slice(0, 12)}--and.html`)) {
        return new Response(metaBytes, { status: 200, headers: { "Content-Length": String(metaBytes.byteLength) } });
      }
      if (parsedUrl.pathname.endsWith(`/manifest--${maniMd5.slice(0, 12)}--ss_and.mani`)) {
        return new Response(mainManifestBytes, { status: 200, headers: { "Content-Length": String(mainManifestBytes.byteLength) } });
      }
      if (parsedUrl.pathname.endsWith(`/asset--${assetMd5.slice(0, 12)}--icon-0.unity3d`)) {
        return new Response(fullBundleBytes, { status: 200, headers: { "Content-Length": String(fullBundleBytes.byteLength) } });
      }
      if (parsedUrl.pathname.endsWith(`/cn-folders--${rev}--${cnPatchShardHex}.json`)) {
        return Response.json({ folders: [cnPatchFolder], files: { [cnPatchFile]: 0 } });
      }
      if (parsedUrl.pathname.endsWith(`/cn-folders--${rev}--${utf8ShardHex}.json`)) {
        return Response.json({ folders: [utf8Folder], files: { [utf8File]: 0 } });
      }
      return new Response("not found", { status: 404 });
    };

    try {
      const env = {
        ASSETS_BASE_URL: "https://github.com/undefined-ux/stellasora-cn-uncensor/releases/download/worker-{platform}-latest",
        PASSTHROUGH_MODE: "redirect",
      };

      const metaResp = await handleRequest(new Request("https://router.example/meta/and.html"), env);
      assert.equal(metaResp.status, 200);
      assert.equal(metaResp.headers.get("X-Router-Action"), "origin-prerendered-meta");
      assert.equal(metaResp.headers.get("ETag"), `"${metaMd5}"`);
      assert.deepEqual(new Uint8Array(await metaResp.arrayBuffer()), metaBytes);

      const maniResp = await handleRequest(
        new Request(`https://router.example/res/and/140/${hash}/ss_and.mani`),
        env,
      );
      assert.equal(maniResp.status, 200);
      assert.equal(maniResp.headers.get("X-Router-Action"), "origin-prerendered-manifest");

      const assetResp = await handleRequest(
        new Request(`https://router.example/res/and/140/${hash}/icon-0.unity3d`),
        env,
      );
      assert.equal(assetResp.status, 200);
      assert.equal(assetResp.headers.get("X-Router-Action"), "origin-full-patch");
      assert.equal(assetResp.headers.get("ETag"), `"${assetMd5}"`);
      assert.equal(await assetResp.text(), "GITHUB_FULL!");

      // Flat LocalResServerUrl request (`//and/<filename>`) resolves exact CN folder hash via shard
      const flatResp = await handleRequest(
        new Request(`https://router.example//and/${cnPatchFile}`),
        env,
      );
      assert.equal(flatResp.status, 302);
      assert.equal(flatResp.headers.get("X-Router-Action"), "cn-passthrough-redirect");
      assert.equal(
        flatResp.headers.get("Location"),
        `https://nova-static.yostar.cn/res/and/${cnPatchFolder}/${cnPatchFile}`,
      );

      // Percent-encoded spaces & non-ASCII filename decodes for shard lookup and stays encoded in Location
      const utf8Resp = await handleRequest(
        new Request("https://router.example/and/%E6%98%9F%20%E7%A9%BA.unity3d"),
        env,
      );
      assert.equal(utf8Resp.status, 302);
      assert.equal(
        utf8Resp.headers.get("Location"),
        `https://nova-static.yostar.cn/res/and/${utf8Folder}/%E6%98%9F%20%E7%A9%BA.unity3d`,
      );

      // Second request for the same shard hits in-isolate cache (no duplicate shard fetch)
      const shardFetchesBefore = fetchedUrls.filter((u) => u.includes(`cn-folders--${rev}--${cnPatchShardHex}.json`)).length;
      const flatResp2 = await handleRequest(
        new Request(`https://router.example/and/${cnPatchFile}`),
        env,
      );
      assert.equal(flatResp2.status, 302);
      assert.equal(
        flatResp2.headers.get("Location"),
        `https://nova-static.yostar.cn/res/and/${cnPatchFolder}/${cnPatchFile}`,
      );
      const shardFetchesAfter = fetchedUrls.filter((u) => u.includes(`cn-folders--${rev}--${cnPatchShardHex}.json`)).length;
      assert.equal(shardFetchesAfter, shardFetchesBefore);
    } finally {
      globalThis.fetch = originalFetch;
    }
  });

  it("enforces IP rate limit (429), global burst circuit breaker (503 / cn-fallback), byte-budget fuse, and kill switch", async () => {
    resetCachesForTest();
    const hash = "73787d6612412a5fcc174839413f276d";
    const fullBundleBytes = new Uint8Array(64).fill(65);
    const workerManifest = {
      schema: 1,
      mode: "prerendered-full",
      platform: "and",
      built_at_utc: "2026-12-02T19:00:00Z",
      cn: { gameVersion: "2.1.1", baseResVer: "1", latestResVer: "2", patchCount: 1, totalManifestAssets: 1 },
      foreign: { region: "intl", gameVersion: "2.1.1", baseResVer: "1", latestResVer: "2", patchCount: 1, totalManifestAssets: 1 },
      summary: { totalFullAssets: 1, totalFullBytes: 64, prerenderedManifests: 0, metaIndexBytes: 0 },
      manifests: [],
      routes: {
        "icon-0.unity3d": { r2Key: "data/full/icon-0.unity3d", md5: "a".repeat(32), size: 64 },
      },
    };
    const store = new Map([
      ["and/worker-manifest.json", new TextEncoder().encode(JSON.stringify(workerManifest))],
      ["and/data/full/icon-0.unity3d", fullBundleBytes],
    ]);

    // 1. Per-IP rate limit -> 429
    const r429 = await handleRequest(
      new Request(`https://router.example/res/and/140/${hash}/icon-0.unity3d`, {
        headers: { "CF-Connecting-IP": "1.2.3.4" },
      }),
      {
        PATCH_BUCKET: makeFakeR2Bucket(store),
        IP_RATE_LIMITER: { async limit() { return { success: false }; } },
      },
    );
    assert.equal(r429.status, 429);
    assert.equal(r429.headers.get("X-Circuit-Breaker"), "ip-rate-limit");

    // 2. Global burst circuit breaker (default 503)
    const r503 = await handleRequest(
      new Request(`https://router.example/res/and/140/${hash}/icon-0.unity3d`),
      {
        PATCH_BUCKET: makeFakeR2Bucket(store),
        GLOBAL_CIRCUIT_BREAKER: { async limit() { return { success: false }; } },
        CIRCUIT_BREAKER_ACTION: "503",
      },
    );
    assert.equal(r503.status, 503);
    assert.equal(r503.headers.get("X-Circuit-Breaker"), "global-burst-limit");

    // 3. Global burst with cn-fallback -> 302 to CN official CDN
    const r302 = await handleRequest(
      new Request(`https://router.example/res/and/140/${hash}/icon-0.unity3d`),
      {
        PATCH_BUCKET: makeFakeR2Bucket(store),
        GLOBAL_CIRCUIT_BREAKER: { async limit() { return { success: false }; } },
        CIRCUIT_BREAKER_ACTION: "cn-fallback",
      },
    );
    assert.equal(r302.status, 302);
    assert.equal(
      r302.headers.get("Location"),
      `https://nova-static.yostar.cn/res/and/140/${hash}/icon-0.unity3d`,
    );

    // 4. Emergency kill switch -> 503
    const rKill = await handleRequest(
      new Request(`https://router.example/res/and/140/${hash}/icon-0.unity3d`),
      { PATCH_BUCKET: makeFakeR2Bucket(store), EMERGENCY_BYPASS: "true" },
    );
    assert.equal(rKill.status, 503);
    assert.equal(rKill.headers.get("X-Circuit-Breaker"), "emergency-bypass");

    // 5. Isolate byte-budget fuse: first 64B request succeeds and trips 50B budget; second request blocked with 503
    resetCachesForTest();
    const byteEnv = {
      PATCH_BUCKET: makeFakeR2Bucket(store),
      WINDOW_MAX_ORIGIN_BYTES: "50",
      CIRCUIT_COOLDOWN_SECONDS: "300",
    };
    const first = await handleRequest(
      new Request(`https://router.example/res/and/140/${hash}/icon-0.unity3d`),
      byteEnv,
    );
    assert.equal(first.status, 200);

    const second = await handleRequest(
      new Request(`https://router.example/res/and/140/${hash}/icon-0.unity3d`),
      byteEnv,
    );
    assert.equal(second.status, 503);
    assert.match(second.headers.get("X-Circuit-Breaker") || "", /^byte-budget-exceeded:/);

    // 6. /health remains 200 and reports isolateFuseTripped=true
    const health = await handleRequest(new Request("https://router.example/health"), byteEnv);
    assert.equal(health.status, 200);
    const healthJson = await health.json();
    assert.equal(healthJson.circuitBreaker.isolateFuseTripped, true);
  });

  it("keeps ETag and payload consistent across rolling releases and falls back cleanly when R2 shard reads fail", async () => {
    resetCachesForTest();
    const oldMd5 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    const newMd5 = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
    const oldBytes = new TextEncoder().encode("OLD_V1_BUNDLE");
    const newBytes = new TextEncoder().encode("NEW_V2_BUNDLE");
    const rev = "112233445566";
    const cnFile = "p_12_u.actor_sd_common.unity3d";
    const cnFolder = "152/d8b4bd4ca343ee31aa647228dae28468";
    const shardHex = folderIndexShard(cnFile, 32).toString(16).padStart(2, "0");

    let liveManifest = {
      schema: 2,
      mode: "prerendered-full",
      platform: "and",
      built_at_utc: "2026-12-04T09:00:00Z",
      cn: { gameVersion: "2.2.0", baseResVer: "1", latestResVer: "13", patchCount: 13, totalManifestAssets: 1 },
      foreign: { region: "intl", gameVersion: "2.2.0", baseResVer: "1", latestResVer: "11", patchCount: 11, totalManifestAssets: 1 },
      summary: { totalFullAssets: 1, totalFullBytes: oldBytes.byteLength, prerenderedManifests: 0, metaIndexBytes: 0 },
      folderIndex: { shards: 32, hash: "fnv1a32", rev, totalEntries: 1, r2Prefix: "folders", flatPrefix: `cn-folders--${rev}--` },
      manifests: [],
      routes: {
        "icon-0.unity3d": {
          r2Key: `data/full/${oldMd5.slice(0, 12)}--icon-0.unity3d`,
          flatName: `asset--${oldMd5.slice(0, 12)}--icon-0.unity3d`,
          md5: oldMd5,
          size: oldBytes.byteLength,
        },
      },
    };

    const originAssets = new Map([
      [`asset--${oldMd5.slice(0, 12)}--icon-0.unity3d`, oldBytes],
    ]);

    // R2 bucket throws on folder shard reads and returns malformed JSON on manifest reads -> must fall back to GitHub origin
    const flakyR2 = {
      async head() {
        throw new Error("R2 transient outage");
      },
      async get(key) {
        if (key.endsWith("worker-manifest-v2.json") || key.endsWith("worker-manifest.json")) {
          return {
            size: 3,
            async json() {
              throw new SyntaxError("corrupt R2 json");
            },
          };
        }
        throw new Error(`R2 get failed for ${key}`);
      },
    };

    const originalFetch = globalThis.fetch;
    globalThis.fetch = async (input) => {
      const urlStr = typeof input === "string" ? input : input.url;
      const parsed = new URL(urlStr);
      const leaf = parsed.pathname.split("/").pop();
      if (leaf === "worker-manifest-v2.json") {
        return Response.json(liveManifest);
      }
      if (leaf === `cn-folders--${rev}--${shardHex}.json`) {
        return Response.json({ folders: [cnFolder], files: { [cnFile]: 0 } });
      }
      const payload = originAssets.get(leaf);
      if (payload) {
        return new Response(payload, { status: 200, headers: { "Content-Length": String(payload.byteLength) } });
      }
      return new Response("not found", { status: 404 });
    };

    try {
      const env = {
        PATCH_BUCKET: flakyR2,
        ASSETS_BASE_URL: "https://github.com/undefined-ux/stellasora-cn-uncensor/releases/download/worker-{platform}-latest",
        PASSTHROUGH_MODE: "redirect",
      };

      // Warm isolate with v1 manifest (R2 throws -> falls back cleanly to GitHub origin)
      const r1 = await handleRequest(new Request("https://router.example/and/icon-0.unity3d"), env);
      assert.equal(r1.status, 200);
      assert.equal(r1.headers.get("ETag"), `"${oldMd5}"`);
      assert.equal(await r1.text(), "OLD_V1_BUNDLE");

      // Rolling release publishes v2 immutable asset while retaining N-1 (v1), then switches liveManifest
      originAssets.set(`asset--${newMd5.slice(0, 12)}--icon-0.unity3d`, newBytes);
      liveManifest = {
        ...liveManifest,
        built_at_utc: "2026-12-04T15:00:00Z",
        routes: {
          "icon-0.unity3d": {
            r2Key: `data/full/${newMd5.slice(0, 12)}--icon-0.unity3d`,
            flatName: `asset--${newMd5.slice(0, 12)}--icon-0.unity3d`,
            md5: newMd5,
            size: newBytes.byteLength,
          },
        },
      };

      // Stale isolate still holding v1 manifest STILL receives OLD_V1_BUNDLE matching ETag=oldMd5!
      const rStale = await handleRequest(new Request("https://router.example/and/icon-0.unity3d"), env);
      assert.equal(rStale.status, 200);
      assert.equal(rStale.headers.get("ETag"), `"${oldMd5}"`);
      assert.equal(await rStale.text(), "OLD_V1_BUNDLE");

      // Flaky R2 folder shard read falls back to GitHub origin and returns exact folder redirect
      const rFolder = await handleRequest(new Request(`https://router.example//and/${cnFile}`), env);
      assert.equal(rFolder.status, 302);
      assert.equal(rFolder.headers.get("Location"), `https://nova-static.yostar.cn/res/and/${cnFolder}/${cnFile}`);

      // Fresh isolate picks up v2 manifest and receives NEW_V2_BUNDLE matching ETag=newMd5
      resetCachesForTest();
      const rNew = await handleRequest(new Request("https://router.example/and/icon-0.unity3d"), env);
      assert.equal(rNew.status, 200);
      assert.equal(rNew.headers.get("ETag"), `"${newMd5}"`);
      assert.equal(await rNew.text(), "NEW_V2_BUNDLE");
    } finally {
      globalThis.fetch = originalFetch;
    }
  });

  it("handles transient manifest 404 cutover windows without poisoning cache or downgrading v2 to legacy v1", async () => {
    resetCachesForTest();
    const v2Md5 = "cccccccccccccccccccccccccccccccc";
    const v1Md5 = "dddddddddddddddddddddddddddddddd";
    const v2Bytes = new TextEncoder().encode("IMMUTABLE_V2_DATA");
    const v1Bytes = new TextEncoder().encode("LEGACY_V1_DATA");

    const v2Manifest = {
      schema: 2,
      mode: "prerendered-full",
      platform: "and",
      built_at_utc: "2026-12-05T07:00:00Z",
      cn: { gameVersion: "2.2.0", baseResVer: "1", latestResVer: "14", patchCount: 14, totalManifestAssets: 1 },
      foreign: { region: "intl", gameVersion: "2.2.0", baseResVer: "1", latestResVer: "12", patchCount: 12, totalManifestAssets: 1 },
      summary: { totalFullAssets: 1, totalFullBytes: v2Bytes.byteLength, prerenderedManifests: 0, metaIndexBytes: 0 },
      manifests: [],
      routes: {
        "icon-0.unity3d": {
          r2Key: `data/full/${v2Md5.slice(0, 12)}--icon-0.unity3d`,
          flatName: `asset--${v2Md5.slice(0, 12)}--icon-0.unity3d`,
          md5: v2Md5,
          size: v2Bytes.byteLength,
        },
      },
    };
    const v1Manifest = {
      schema: 1,
      mode: "prerendered-full",
      platform: "and",
      built_at_utc: "2026-12-04T09:00:00Z",
      cn: { gameVersion: "2.2.0", baseResVer: "1", latestResVer: "14", patchCount: 14, totalManifestAssets: 1 },
      foreign: { region: "intl", gameVersion: "2.2.0", baseResVer: "1", latestResVer: "12", patchCount: 12, totalManifestAssets: 1 },
      summary: { totalFullAssets: 1, totalFullBytes: v1Bytes.byteLength, prerenderedManifests: 0, metaIndexBytes: 0 },
      manifests: [],
      routes: {
        "icon-0.unity3d": {
          r2Key: "data/full/icon-0.unity3d",
          md5: v1Md5,
          size: v1Bytes.byteLength,
        },
      },
    };

    let v2Available = false;
    let v1Available = false;

    const originalFetch = globalThis.fetch;
    const originalNow = Date.now;
    let fakeNow = 1_700_000_000_000;
    Date.now = () => fakeNow;

    globalThis.fetch = async (input) => {
      const urlStr = typeof input === "string" ? input : input.url;
      const leaf = new URL(urlStr).pathname.split("/").pop();
      if (leaf === "worker-manifest-v2.json") {
        return v2Available ? Response.json(v2Manifest) : new Response("not found", { status: 404 });
      }
      if (leaf === "worker-manifest.json") {
        return v1Available ? Response.json(v1Manifest) : new Response("not found", { status: 404 });
      }
      if (leaf === `asset--${v2Md5.slice(0, 12)}--icon-0.unity3d`) {
        return new Response(v2Bytes, { status: 200, headers: { "Content-Length": String(v2Bytes.byteLength) } });
      }
      if (leaf === "icon-0.unity3d") {
        return new Response(v1Bytes, { status: 200, headers: { "Content-Length": String(v1Bytes.byteLength) } });
      }
      return new Response("not found", { status: 404 });
    };

    try {
      const env = {
        ASSETS_BASE_URL: "https://github.com/undefined-ux/stellasora-cn-uncensor/releases/download/worker-{platform}-latest",
        PASSTHROUGH_MODE: "redirect",
        CACHE_TTL_SECONDS: "120",
      };

      // 1. Cold start during transient 404 cutover window -> does NOT poison cache
      const rColdMiss = await handleRequest(new Request("https://router.example/and/icon-0.unity3d"), env);
      assert.equal(rColdMiss.status, 302);

      // 2. Origin recovers 1 second later -> next request IMMEDIATELY loads v2 manifest without waiting 120s!
      v2Available = true;
      v1Available = true;
      fakeNow += 1_000;
      const rRecovered = await handleRequest(new Request("https://router.example/and/icon-0.unity3d"), env);
      assert.equal(rRecovered.status, 200);
      assert.equal(rRecovered.headers.get("ETag"), `"${v2Md5}"`);
      assert.equal(await rRecovered.text(), "IMMUTABLE_V2_DATA");

      // 3. TTL expires while worker-manifest-v2.json is briefly 404 during --clobber (while legacy v1 is 200):
      //    Worker MUST keep serving cached v2 (stale-while-error), NEVER downgrade to v1 or drop to 302!
      v2Available = false;
      fakeNow += 121_000;
      const rStaleV2 = await handleRequest(new Request("https://router.example/and/icon-0.unity3d"), env);
      assert.equal(rStaleV2.status, 200);
      assert.equal(rStaleV2.headers.get("ETag"), `"${v2Md5}"`);
      assert.equal(await rStaleV2.text(), "IMMUTABLE_V2_DATA");
    } finally {
      globalThis.fetch = originalFetch;
      Date.now = originalNow;
    }
  });

  it("prioritizes R2 v2 over R2 v1 and retains cached R2 v2 if R2 v2 transiently disappears", async () => {
    resetCachesForTest();
    const v2Md5 = "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee";
    const v1Md5 = "ffffffffffffffffffffffffffffffff";
    const v2Bytes = new TextEncoder().encode("R2_V2_BUNDLE");
    const v1Bytes = new TextEncoder().encode("R2_V1_BUNDLE");

    const v2Manifest = {
      schema: 2,
      mode: "prerendered-full",
      platform: "and",
      built_at_utc: "2026-12-05T08:00:00Z",
      cn: { gameVersion: "2.2.0", baseResVer: "1", latestResVer: "14", patchCount: 14, totalManifestAssets: 1 },
      foreign: { region: "intl", gameVersion: "2.2.0", baseResVer: "1", latestResVer: "12", patchCount: 12, totalManifestAssets: 1 },
      summary: { totalFullAssets: 1, totalFullBytes: v2Bytes.byteLength, prerenderedManifests: 0, metaIndexBytes: 0 },
      manifests: [],
      routes: {
        "icon-0.unity3d": {
          r2Key: `data/full/${v2Md5.slice(0, 12)}--icon-0.unity3d`,
          flatName: `asset--${v2Md5.slice(0, 12)}--icon-0.unity3d`,
          md5: v2Md5,
          size: v2Bytes.byteLength,
        },
      },
    };
    const v1Manifest = {
      schema: 1,
      mode: "prerendered-full",
      platform: "and",
      built_at_utc: "2026-12-04T09:00:00Z",
      cn: { gameVersion: "2.2.0", baseResVer: "1", latestResVer: "14", patchCount: 14, totalManifestAssets: 1 },
      foreign: { region: "intl", gameVersion: "2.2.0", baseResVer: "1", latestResVer: "12", patchCount: 12, totalManifestAssets: 1 },
      summary: { totalFullAssets: 1, totalFullBytes: v1Bytes.byteLength, prerenderedManifests: 0, metaIndexBytes: 0 },
      manifests: [],
      routes: {
        "icon-0.unity3d": {
          r2Key: "data/full/icon-0.unity3d",
          md5: v1Md5,
          size: v1Bytes.byteLength,
        },
      },
    };

    const store = new Map([
      ["and/worker-manifest-v2.json", new TextEncoder().encode(JSON.stringify(v2Manifest))],
      ["and/worker-manifest.json", new TextEncoder().encode(JSON.stringify(v1Manifest))],
      [`and/data/full/${v2Md5.slice(0, 12)}--icon-0.unity3d`, v2Bytes],
      ["and/data/full/icon-0.unity3d", v1Bytes],
    ]);

    const originalFetch = globalThis.fetch;
    const originalNow = Date.now;
    let fakeNow = 1_700_000_000_000;
    Date.now = () => fakeNow;

    let originV2Fetches = 0;
    globalThis.fetch = async (input) => {
      const urlStr = typeof input === "string" ? input : input.url;
      if (urlStr.endsWith("/worker-manifest-v2.json")) {
        originV2Fetches++;
        return new Response("not found", { status: 404 });
      }
      throw new Error(`Unexpected origin fetch: ${urlStr}`);
    };

    try {
      const env = {
        PATCH_BUCKET: makeFakeR2Bucket(store),
        ASSETS_BASE_URL: "https://github.com/undefined-ux/stellasora-cn-uncensor/releases/download/worker-{platform}-latest",
        CACHE_TTL_SECONDS: "120",
      };

      // 1. Both R2 v2 and R2 v1 exist -> loads R2 v2 without touching origin
      const r1 = await handleRequest(new Request("https://router.example/and/icon-0.unity3d"), env);
      assert.equal(r1.status, 200);
      assert.equal(r1.headers.get("X-Router-Action"), "r2-full-patch");
      assert.equal(r1.headers.get("ETag"), `"${v2Md5}"`);
      assert.equal(await r1.text(), "R2_V2_BUNDLE");
      assert.equal(originV2Fetches, 0);

      // 2. R2 v2 temporarily disappears after TTL while R2 v1 still exists and origin v2 is 404 ->
      //    retains cached v2 instead of downgrading to R2 v1
      store.delete("and/worker-manifest-v2.json");
      fakeNow += 121_000;
      const r2 = await handleRequest(new Request("https://router.example/and/icon-0.unity3d"), env);
      assert.equal(r2.status, 200);
      assert.equal(r2.headers.get("ETag"), `"${v2Md5}"`);
      assert.equal(await r2.text(), "R2_V2_BUNDLE");
      assert.equal(originV2Fetches, 1);
    } finally {
      globalThis.fetch = originalFetch;
      Date.now = originalNow;
    }
  });
});
