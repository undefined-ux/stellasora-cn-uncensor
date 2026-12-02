import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { handleRequest, parseResourcePath, resetCachesForTest } from "../src/index.ts";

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
  it("parses all supported game CDN request path formats", () => {
    const hash = "73787d6612412a5fcc174839413f276d";
    assert.deepEqual(parseResourcePath(`/res/and/140/${hash}/icon-0.unity3d`), {
      platform: "and",
      filename: "icon-0.unity3d",
      cnRelativePath: `/res/and/140/${hash}/icon-0.unity3d`,
    });
    assert.deepEqual(parseResourcePath(`/and/140/${hash}/ss_and.mani`), {
      platform: "and",
      filename: "ss_and.mani",
      cnRelativePath: `/res/and/140/${hash}/ss_and.mani`,
    });
    assert.deepEqual(parseResourcePath(`/140/${hash}/other.unity3d`), {
      platform: "and",
      filename: "other.unity3d",
      cnRelativePath: `/res/and/140/${hash}/other.unity3d`,
    });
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

    const workerManifest = {
      schema: 1,
      mode: "prerendered-full",
      platform: "and",
      built_at_utc: "2026-12-02T18:00:00Z",
      cn: { gameVersion: "2.1.1", baseResVer: "2610161355", latestResVer: "2611261959", patchCount: 11, totalManifestAssets: 21718 },
      foreign: { region: "intl", gameVersion: "2.1.1", baseResVer: "2610161408", latestResVer: "2611251726", patchCount: 9, totalManifestAssets: 21948 },
      summary: { totalFullAssets: 1, totalFullBytes: fullBundleBytes.byteLength, prerenderedManifests: 1, metaIndexBytes: metaBytes.byteLength },
      manifests: ["ss_and.mani"],
      routes: {
        "icon-0.unity3d": {
          r2Key: "data/full/icon-0.unity3d",
          md5: "cafecafecafecafecafecafecafecafe",
          size: fullBundleBytes.byteLength,
        },
      },
    };

    const originalFetch = globalThis.fetch;
    globalThis.fetch = async (input) => {
      const urlStr = typeof input === "string" ? input : input.url;
      if (urlStr.endsWith("/worker-manifest.json")) {
        return Response.json(workerManifest);
      }
      if (urlStr.endsWith("/meta--and.html")) {
        return new Response(metaBytes, { status: 200, headers: { "Content-Length": String(metaBytes.byteLength) } });
      }
      if (urlStr.endsWith("/manifest--ss_and.mani")) {
        return new Response(mainManifestBytes, { status: 200, headers: { "Content-Length": String(mainManifestBytes.byteLength) } });
      }
      if (urlStr.endsWith("/icon-0.unity3d")) {
        return new Response(fullBundleBytes, { status: 200, headers: { "Content-Length": String(fullBundleBytes.byteLength) } });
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
      assert.equal(await assetResp.text(), "GITHUB_FULL!");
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
});
