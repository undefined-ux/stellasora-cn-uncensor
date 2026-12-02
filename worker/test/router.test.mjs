import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { CN_INDEX_KEY, decodeCdnIndex, encodeCdnIndex } from "../src/cdn-index.ts";
import { handleRequest, resetCachesForTest } from "../src/index.ts";
import { md5Hex } from "../src/md5.ts";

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

describe("Cloudflare Worker Router", () => {
  it("computes standard RFC 1321 MD5 hashes", () => {
    assert.equal(md5Hex(""), "d41d8cd98f00b204e9800998ecf8427e");
    assert.equal(md5Hex("hello world"), "5eb63bbbe01eeed093cb22bb8f5acdc3");
  });

  it("round-trips AES-128-CBC + Protobuf CDN index", async () => {
    const entries = new Map([
      [
        "ss_and.mani",
        {
          filename: "ss_and.mani",
          folder: "140/73787d6612412a5fcc174839413f276d",
          checksum: "11111111111111111111111111111111",
          version: 140,
          folderHash: "73787d6612412a5fcc174839413f276d",
        },
      ],
      [
        "icon-0.unity3d",
        {
          filename: "icon-0.unity3d",
          folder: "141/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
          checksum: "22222222222222222222222222222222",
          version: 141,
          folderHash: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        },
      ],
    ]);

    const encrypted = await encodeCdnIndex(entries, CN_INDEX_KEY);
    const decoded = await decodeCdnIndex(encrypted, CN_INDEX_KEY);
    assert.equal(decoded.size, 2);
    assert.deepEqual(decoded.get("icon-0.unity3d"), entries.get("icon-0.unity3d"));
  });

  it("rewrites /meta/and.html, manifests, serves R2 local with Range, and routes alias/passthrough", async () => {
    resetCachesForTest();
    const folderHash = "73787d6612412a5fcc174839413f276d";
    const localPayload = new TextEncoder().encode("UNCENSORED_ICON_BUNDLE_BYTES_0123456789");
    const localMd5 = md5Hex(localPayload);
    const aliasPayload = new TextEncoder().encode("INTL_CHAR_2D_BYTES");
    const aliasMd5 = md5Hex(aliasPayload);

    const officialIconMd5 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    const officialCharMd5 = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
    const officialOtherMd5 = "cccccccccccccccccccccccccccccccc";

    const mainManifest = [
      "$RES_VER:2611261959",
      "$BIN_DIFF_PATCH_VER:1",
      "$BIN_DIFF_PATCH_INFO:1|2611261959|2|300|0",
      `icon-0.unity3d|${officialIconMd5}|100|1111|0`,
      `char_2d_10801.unity3d|${officialCharMd5}|200|2222|0`,
      `other.unity3d|${officialOtherMd5}|50|3333|0`,
    ].join("\n");

    const patchManifest = [
      "$RES_VER:2611261959",
      "$BIN_DIFF_PATCH_FILE:p_1_u.icon-0.unity3d|dddddddddddddddddddddddddddddddd|120|0",
      "$BIN_DIFF_PATCH_FILE:p_1_n.other.unity3d|cccccccccccccccccccccccccccccccc|180|0",
      `icon-0.unity3d|${officialIconMd5}|100|1111|0`,
      `other.unity3d|${officialOtherMd5}|50|3333|0`,
    ].join("\n");

    const cnIndex = new Map([
      [
        "ss_and.mani",
        {
          filename: "ss_and.mani",
          folder: `140/${folderHash}`,
          checksum: md5Hex(mainManifest),
          version: 140,
          folderHash,
        },
      ],
      [
        "p_1_m.ss_and.mani",
        {
          filename: "p_1_m.ss_and.mani",
          folder: `140/${folderHash}`,
          checksum: md5Hex(patchManifest),
          version: 140,
          folderHash,
        },
      ],
      [
        "icon-0.unity3d",
        {
          filename: "icon-0.unity3d",
          folder: `140/${folderHash}`,
          checksum: officialIconMd5,
          version: 140,
          folderHash,
        },
      ],
      [
        "char_2d_10801.unity3d",
        {
          filename: "char_2d_10801.unity3d",
          folder: `140/${folderHash}`,
          checksum: officialCharMd5,
          version: 140,
          folderHash,
        },
      ],
      [
        "other.unity3d",
        {
          filename: "other.unity3d",
          folder: `140/${folderHash}`,
          checksum: officialOtherMd5,
          version: 140,
          folderHash,
        },
      ],
    ]);

    const encryptedCnIndex = await encodeCdnIndex(cnIndex, CN_INDEX_KEY);

    const routesDoc = {
      schema: 1,
      mode: "full-pack",
      platform: "and",
      cn: { gameVersion: "2.1.1", baseResVer: "2610161355", latestResVer: "2611261959", patchCount: 1 },
      foreign: { region: "intl", gameVersion: "2.1.1", baseResVer: "2610161408", latestResVer: "2611251726", patchCount: 1 },
      summary: { totalRoutes: 2, aliasCount: 1, localOverlayCount: 1 },
      routes: {
        "icon-0.unity3d": {
          action: "local",
          proxyTarget: "data/full/icon-0.unity3d",
          official: { md5: officialIconMd5, size: 100, crc: "1111" },
          target: {
            localPath: "data/full/icon-0.unity3d",
            md5: localMd5,
            size: localPayload.byteLength,
            crc: "9999",
          },
        },
        "char_2d_10801.unity3d": {
          action: "alias",
          proxyTarget: `https://nova-static.stargazer-games.com/res/and/140/${folderHash}/char_2d_10801.unity3d`,
          official: { md5: officialCharMd5, size: 200, crc: "2222" },
          target: {
            url: `https://nova-static.stargazer-games.com/res/and/140/${folderHash}/char_2d_10801.unity3d`,
            md5: aliasMd5,
            size: aliasPayload.byteLength,
            crc: "8888",
          },
        },
      },
    };

    const r2Store = new Map([
      ["and/proxy-routes.json", new TextEncoder().encode(JSON.stringify(routesDoc))],
      ["and/data/full/icon-0.unity3d", localPayload],
    ]);

    const originalFetch = globalThis.fetch;
    globalThis.fetch = async (input) => {
      const urlStr = typeof input === "string" ? input : input.url;
      if (urlStr.endsWith("/meta/and.html")) {
        return new Response(encryptedCnIndex, { status: 200 });
      }
      if (urlStr.endsWith("/ss_and.mani")) {
        return new Response(mainManifest, { status: 200 });
      }
      if (urlStr.endsWith("/p_1_m.ss_and.mani")) {
        return new Response(patchManifest, { status: 200 });
      }
      if (urlStr.includes("stargazer-games.com") && urlStr.endsWith("/char_2d_10801.unity3d")) {
        return new Response(aliasPayload, { status: 200 });
      }
      return new Response("not found", { status: 404 });
    };

    try {
      const env = {
        PATCH_BUCKET: makeFakeR2Bucket(r2Store),
        ALIAS_MODE: "proxy",
        PASSTHROUGH_MODE: "redirect",
        R2_PREFIX: "and",
      };

      // 1. Health / status endpoint
      const healthResp = await handleRequest(new Request("https://router.example/health"), env);
      assert.equal(healthResp.status, 200);
      const healthJson = await healthResp.json();
      assert.equal(healthJson.r2Bound, true);
      assert.equal(healthJson.summary.totalRoutes, 2);

      // 2. Rewritten ss_and.mani (patch info updated: p_1_u.icon-0 stripped -> 1 patch, 180 bytes)
      const maniResp = await handleRequest(
        new Request(`https://router.example/res/and/140/${folderHash}/ss_and.mani`),
        env,
      );
      assert.equal(maniResp.status, 200);
      const maniText = await maniResp.text();
      assert.match(maniText, /\$BIN_DIFF_PATCH_INFO:1\|2611261959\|1\|180\|0/);
      assert.match(maniText, new RegExp(`icon-0\\.unity3d\\|${localMd5}\\|${localPayload.byteLength}\\|9999\\|0`));
      assert.match(maniText, new RegExp(`char_2d_10801\\.unity3d\\|${aliasMd5}\\|${aliasPayload.byteLength}\\|8888\\|0`));

      // 3. Rewritten /meta/and.html matches rewritten manifest MD5 and routed asset MD5s
      const metaResp = await handleRequest(new Request("https://router.example/meta/and.html"), env);
      assert.equal(metaResp.status, 200);
      const decodedMeta = await decodeCdnIndex(new Uint8Array(await metaResp.arrayBuffer()), CN_INDEX_KEY);
      assert.equal(decodedMeta.get("ss_and.mani").checksum, md5Hex(maniText));
      assert.equal(decodedMeta.get("icon-0.unity3d").checksum, localMd5);
      assert.equal(decodedMeta.get("char_2d_10801.unity3d").checksum, aliasMd5);

      // 4. Local asset served from R2 with Range support
      const rangeResp = await handleRequest(
        new Request(`https://router.example/res/and/140/${folderHash}/icon-0.unity3d`, {
          headers: { Range: "bytes=0-9" },
        }),
        env,
      );
      assert.equal(rangeResp.status, 206);
      assert.equal(rangeResp.headers.get("Content-Range"), `bytes 0-9/${localPayload.byteLength}`);
      assert.equal(await rangeResp.text(), "UNCENSORED");

      // 5. Alias asset proxied from International CDN
      const aliasResp = await handleRequest(
        new Request(`https://router.example/res/and/140/${folderHash}/char_2d_10801.unity3d`),
        env,
      );
      assert.equal(aliasResp.status, 200);
      assert.equal(aliasResp.headers.get("X-Router-Action"), "intl-alias-proxy");
      assert.equal(await aliasResp.text(), "INTL_CHAR_2D_BYTES");

      // 6. Non-routed asset redirected to CN official CDN
      const passResp = await handleRequest(
        new Request(`https://router.example/res/and/140/${folderHash}/other.unity3d`),
        env,
      );
      assert.equal(passResp.status, 302);
      assert.equal(
        passResp.headers.get("Location"),
        `https://nova-static.yostar.cn/res/and/140/${folderHash}/other.unity3d`,
      );
    } finally {
      globalThis.fetch = originalFetch;
    }
  });
});
