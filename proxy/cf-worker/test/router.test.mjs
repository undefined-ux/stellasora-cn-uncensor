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

describe("Zero-CPU Cloudflare Worker R2 Router", () => {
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

  it("serves pre-rendered /meta/and.html, manifests, and R2 full patches with Range and 302 passthrough", async () => {
    resetCachesForTest();
    const hash = "73787d6612412a5fcc174839413f276d";
    const metaBytes = new Uint8Array([1, 2, 3, 4, 5, 6, 7, 8]);
    const mainManifestBytes = new TextEncoder().encode("$RES_VER:2611261959\nicon-0.unity3d|deadbeef|38|9999|0\n");
    const fullBundleBytes = new TextEncoder().encode("FULL_UNCENSORED_ICON_BUNDLE_0123456789");

    const workerManifest = {
      schema: 1,
      mode: "r2-prerendered-full",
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

    const env = {
      PATCH_BUCKET: makeFakeR2Bucket(store),
      PASSTHROUGH_MODE: "redirect",
    };

    // 1. Status endpoint
    const statusResp = await handleRequest(new Request("https://router.example/_router/status"), env);
    assert.equal(statusResp.status, 200);
    const statusJson = await statusResp.json();
    assert.equal(statusJson.mode, "r2-prerendered-full");
    assert.equal(statusJson.summary.totalFullAssets, 1);

    // 2. Pre-rendered /meta/and.html straight from R2
    const metaResp = await handleRequest(new Request("https://router.example/meta/and.html"), env);
    assert.equal(metaResp.status, 200);
    assert.equal(metaResp.headers.get("X-Router-Action"), "r2-prerendered-meta");
    assert.deepEqual(new Uint8Array(await metaResp.arrayBuffer()), metaBytes);

    // 3. Pre-rendered ss_and.mani straight from R2
    const maniResp = await handleRequest(
      new Request(`https://router.example/res/and/140/${hash}/ss_and.mani`),
      env,
    );
    assert.equal(maniResp.status, 200);
    assert.equal(maniResp.headers.get("X-Router-Action"), "r2-prerendered-manifest");
    assert.match(await maniResp.text(), /icon-0\.unity3d\|deadbeef/);

    // 4. Full patch asset from R2 with Range (206) and p_k_n.<name> alias mapping
    const rangeResp = await handleRequest(
      new Request(`https://router.example/res/and/140/${hash}/p_3_n.icon-0.unity3d`, {
        headers: { Range: "bytes=0-14" },
      }),
      env,
    );
    assert.equal(rangeResp.status, 206);
    assert.equal(rangeResp.headers.get("X-Router-Action"), "r2-full-patch");
    assert.equal(rangeResp.headers.get("Content-Range"), `bytes 0-14/${fullBundleBytes.byteLength}`);
    assert.equal(await rangeResp.text(), "FULL_UNCENSORED");

    // 5. Non-routed official asset -> instant 302 redirect to CN CDN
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
});
