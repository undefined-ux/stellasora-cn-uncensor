import test from "node:test";
import assert from "node:assert/strict";
import { appendNameQuery, handleRequest, parseLfsPointer, parsePatchRoute } from "../src/index.js";

const ENV = {
  CNB_BASE_URL: "https://cnb.cool",
  CNB_REPO: "undefined-ux/stellasora-cn-uncensor",
  CNB_BRANCH: "patch",
  GITHUB_REPO: "undefined-ux/stellasora-cn-uncensor",
  GITHUB_WORKFLOW: "build-patch.yml",
};

const SAMPLE_SHA = "4d74b7bb3a5543476a7c9ad87d7a7c81a1a265f24019eb6bcade049312b3cf9a";
const SAMPLE_POINTER = [
  "version https://git-lfs.github.com/spec/v1",
  `oid sha256:${SAMPLE_SHA}`,
  "size 3725160",
  "",
].join("\n");

test("homepage renders GitHub CI status, CN/INTL versions, and platform usage tabs without leaking credentials", async () => {
  const calls = [];
  const env = {
    ...ENV,
    CNB_BRANCH: "release/v2",
    CNB_TOKEN: "private-cnb-secret",
    GITHUB_TOKEN: "private-gh-secret",
  };
  const page = await handleRequest(new Request("https://proxy.example.com/"), env, async (url, init) => {
    calls.push([url, init.headers?.Authorization]);
    if (url.startsWith("https://api.github.com/")) {
      return new Response(
        JSON.stringify({
          workflow_runs: [
            {
              status: "completed",
              conclusion: "success",
              html_url: "https://github.com/undefined-ux/stellasora-cn-uncensor/actions/runs/12345",
              updated_at: "2026-12-15T06:00:00Z",
            },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.endsWith("versions.json")) {
      return new Response(
        JSON.stringify({
          release_version: "202612150600",
          platforms: {
            windows: { cn: 2610161421, intl: 2610161400 },
            android: { cn: 2610161422, intl: 2610161401 },
            ios: { cn: 2610161423, intl: 2610161402 },
          },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.endsWith("ss_ios.mani")) throw new Error("timeout");
    if (url.endsWith("ss_and.mani")) return new Response("$RES_VER:<script>bad</script>");
    return new Response("$RES_VER:2610161421\r\n$CLIENT_VER:2.0.0\r\n");
  });
  const html = await page.text();
  assert.match(page.headers.get("content-type"), /text\/html/);
  assert.match(html, /构建成功/);
  assert.match(html, /Release 202612150600/);
  assert.match(html, /2610161421/);
  assert.match(html, /2610161400/);
  assert.match(html, /2\.0\.0/);
  assert.match(html, /https:\/\/proxy\.example\.com\/patch/);
  assert.match(html, /Windows 使用说明/);
  assert.match(html, /Android 使用说明/);
  assert.match(html, /iOS 使用说明/);
  assert.match(
    html,
    /https:\/\/cnb\.cool\/undefined-ux\/stellasora-cn-uncensor\/-\/releases\/download\/windows-helper\/stella-helper\.exe/,
  );
  assert.match(
    html,
    /https:\/\/github\.com\/undefined-ux\/stellasora-cn-uncensor\/releases\/download\/windows-helper\/stella-helper\.exe/,
  );
  assert.match(
    html,
    /https:\/\/cnb\.cool\/undefined-ux\/stellasora-cn-uncensor\/-\/releases\/download\/android-helper\/stella-helper-android\.apk/,
  );
  assert.match(
    html,
    /https:\/\/github\.com\/undefined-ux\/stellasora-cn-uncensor\/releases\/download\/android-helper\/stella-helper-android\.apk/,
  );
  assert.match(html, /href="\/llm\.txt"/);
  assert.match(html, /ios-mitm-windows-x64\.zip/);
  assert.match(html, /ios-mitm-macos-arm64\.tar\.gz/);
  assert.match(html, /ios-mitm-linux-x64\.tar\.gz/);
  assert.equal(page.headers.get("vary"), "User-Agent");
  assert.doesNotMatch(html, /private-cnb-secret|private-gh-secret|<script>/);
  assert.deepEqual(
    calls.filter(([url]) => url.startsWith("https://api.github.com/")),
    [
      [
        "https://api.github.com/repos/undefined-ux/stellasora-cn-uncensor/actions/workflows/build-patch.yml/runs?per_page=1",
        "Bearer private-gh-secret",
      ],
    ],
  );
  assert.deepEqual(
    calls.filter(([url]) => url.includes("/raw/release%2Fv2/")).map(([url]) => url),
    [
      "https://cnb.cool/undefined-ux/stellasora-cn-uncensor/-/git/raw/release%2Fv2/versions.json",
      "https://cnb.cool/undefined-ux/stellasora-cn-uncensor/-/git/raw/release%2Fv2/win/ss_win.mani",
      "https://cnb.cool/undefined-ux/stellasora-cn-uncensor/-/git/raw/release%2Fv2/android/ss_and.mani",
      "https://cnb.cool/undefined-ux/stellasora-cn-uncensor/-/git/raw/release%2Fv2/ios/ss_ios.mani",
    ],
  );
});

test("CI failures stay separate from health checks and homepage HEAD", async () => {
  let calls = 0;
  const get = (path, method = "GET") => handleRequest(new Request("https://proxy.example.com" + path, { method }),
    { ...ENV, CNB_TOKEN: "token" }, async () => {
      calls++;
      return new Response(null, { status: 401 });
    });
  assert.equal((await (await get("/health")).json()).ok, true);
  assert.equal((await get("/", "HEAD")).body, null);
  assert.equal(calls, 0);
  assert.match(await (await get("/")).text(), /CI 状态不可用/);
});

test("parsePatchRoute validates platforms and filenames", () => {
  assert.deepEqual(parsePatchRoute("/patch/win/ss_win.mani"), {
    platform: "win",
    filename: "ss_win.mani",
    repoPath: "win/ss_win.mani",
    isManifest: true,
  });
  assert.deepEqual(parsePatchRoute("/patch/and/char_2d_10801.unity3d"), {
    platform: "and",
    filename: "char_2d_10801.unity3d",
    repoPath: "android/char_2d_10801.unity3d",
    isManifest: false,
  });
  assert.deepEqual(parsePatchRoute("/patch/ios/ss_ios.mani"), {
    platform: "ios",
    filename: "ss_ios.mani",
    repoPath: "ios/ss_ios.mani",
    isManifest: true,
  });
  assert.equal(parsePatchRoute("/patch/win/../secret"), null);
  assert.equal(parsePatchRoute("/patch/linux/ss_linux.mani"), null);
  assert.equal(parsePatchRoute("/other/win/ss_win.mani"), null);
});

test("parseLfsPointer parses valid pointer and rejects non-pointer text", () => {
  assert.deepEqual(parseLfsPointer(SAMPLE_POINTER), {
    sha256: SAMPLE_SHA,
    size: 3725160,
  });
  assert.equal(parseLfsPointer("not a pointer"), null);
});

test("CNB manifest route returns 302 directly to CNB raw URL", async () => {
  let called = false;
  const fakeFetch = async () => {
    called = true;
    throw new Error("should not fetch upstream for .mani");
  };
  const res = await handleRequest(
    new Request("https://proxy.example.com/cnb/patch/win/ss_win.mani"),
    ENV,
    fakeFetch,
  );
  assert.equal(called, false);
  assert.equal(res.status, 302);
  assert.equal(
    res.headers.get("Location"),
    "https://cnb.cool/undefined-ux/stellasora-cn-uncensor/-/git/raw/patch/win/ss_win.mani",
  );
  assert.equal(res.headers.get("Cache-Control"), "no-store");
});

test("CNB unity3d route parses LFS pointer SHA256 and 302 redirects to LFS download href", async () => {
  const calls = [];
  const fakeFetch = async (url, init) => {
    calls.push({ url, method: init?.method, body: init?.body });
    if (url.includes("/-/git/raw/")) {
      return new Response(SAMPLE_POINTER, { status: 200 });
    }
    if (url.endsWith("/info/lfs/objects/batch")) {
      const reqBody = JSON.parse(init.body);
      assert.equal(reqBody.operation, "download");
      assert.deepEqual(reqBody.objects, [{ oid: SAMPLE_SHA, size: 3725160 }]);
      return new Response(
        JSON.stringify({
          transfer: "basic",
          objects: [
            {
              oid: SAMPLE_SHA,
              size: 3725160,
              actions: {
                download: {
                  href: "https://lfs-cdn.example.com/obj/" + SAMPLE_SHA + "?sig=abc",
                  expires_in: 600,
                },
              },
            },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/vnd.git-lfs+json" } },
      );
    }
    throw new Error("Unexpected URL: " + url);
  };

  const res = await handleRequest(
    new Request("https://proxy.example.com/cnb/patch/win/char_2d_10801.unity3d"),
    ENV,
    fakeFetch,
  );
  assert.equal(res.status, 302);
  assert.equal(
    res.headers.get("Location"),
    "https://lfs-cdn.example.com/obj/" + SAMPLE_SHA + "?sig=abc&name=char_2d_10801.unity3d",
  );
  assert.equal(res.headers.get("X-LFS-SHA256"), SAMPLE_SHA);
  assert.equal(calls.length, 2);
});

test("LFS_DIRECT_URL_TEMPLATE skips Batch API and redirects using SHA256 with ?name", async () => {
  const fakeFetch = async (url) => {
    if (url.includes("/-/git/raw/")) {
      return new Response(SAMPLE_POINTER, { status: 200 });
    }
    throw new Error("Should not call Batch API when template is configured");
  };

  const res = await handleRequest(
    new Request("https://proxy.example.com/cnb/patch/and/char_2d_10801.unity3d"),
    { ...ENV, LFS_DIRECT_URL_TEMPLATE: "{base}/{repo}/-/lfs/{sha256}" },
    fakeFetch,
  );
  assert.equal(res.status, 302);
  assert.equal(
    res.headers.get("Location"),
    `https://cnb.cool/undefined-ux/stellasora-cn-uncensor/-/lfs/${SAMPLE_SHA}?name=char_2d_10801.unity3d`,
  );
});

test("appendNameQuery preserves presigned URLs and existing name params", () => {
  assert.equal(
    appendNameQuery("https://cos.example.com/obj?q-signature=deadbeef", "icon-0.unity3d"),
    "https://cos.example.com/obj?q-signature=deadbeef",
  );
  assert.equal(
    appendNameQuery("https://cnb.cool/a/b/-/lfs/123?name=custom.unity3d", "icon-0.unity3d"),
    "https://cnb.cool/a/b/-/lfs/123?name=custom.unity3d",
  );
});

test("returns 404 when upstream file does not exist and 405 for POST", async () => {
  const fakeFetch = async () => new Response("Not Found", { status: 404 });
  const notFound = await handleRequest(
    new Request("https://proxy.example.com/cnb/patch/win/missing.unity3d"),
    ENV,
    fakeFetch,
  );
  assert.equal(notFound.status, 404);

  const invalidCnbPrefix = await handleRequest(
    new Request("https://proxy.example.com/cnb/win/ss_win.mani"),
    ENV,
    fakeFetch,
  );
  assert.equal(invalidCnbPrefix.status, 404);

  const methodNotAllowed = await handleRequest(
    new Request("https://proxy.example.com/cnb/patch/win/ss_win.mani", { method: "POST" }),
    ENV,
    fakeFetch,
  );
  assert.equal(methodNotAllowed.status, 405);
});

test("homepage selects default tab based on User-Agent", async () => {
  const noopFetch = async () => new Response("", { status: 404 });
  const renderWithUa = async (ua) => {
    const res = await handleRequest(
      new Request("https://proxy.example.com/", { headers: { "User-Agent": ua } }),
      ENV,
      noopFetch,
    );
    return await res.text();
  };

  const iosHtml = await renderWithUa("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)");
  assert.match(iosHtml, /id="tab-ios" checked/);
  assert.doesNotMatch(iosHtml, /id="tab-win" checked/);

  const andHtml = await renderWithUa("Mozilla/5.0 (Linux; Android 15; Pixel 9)");
  assert.match(andHtml, /id="tab-and" checked/);

  const winHtml = await renderWithUa("Mozilla/5.0 (Windows NT 10.0; Win64; x64)");
  assert.match(winHtml, /id="tab-win" checked/);
});

test("badge endpoint returns CN/INTL versions as SVG or Shields.io JSON and 404 for unknown", async () => {
  const calls = [];
  const fakeFetch = async (url) => {
    calls.push(url);
    if (url.endsWith("versions.json")) {
      return new Response(
        JSON.stringify({
          release_version: "202612150835",
          platforms: {
            windows: { cn: 2612041347, intl: 2612041335 },
            android: { cn: 2612041346, intl: 2612041333 },
          },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.endsWith("win/ss_win.mani")) {
      return new Response("$RES_VER:202612150835\r\n$CLIENT_VER:2.0.0\r\n");
    }
    if (url.endsWith("ios/ss_ios.mani")) {
      return new Response("$RES_VER:202612150835\n");
    }
    return new Response("Not Found", { status: 404 });
  };

  const winSvgRes = await handleRequest(new Request("https://proxy.example.com/badge/win.svg"), ENV, fakeFetch);
  assert.equal(winSvgRes.status, 200);
  assert.match(winSvgRes.headers.get("content-type"), /image\/svg\+xml/);
  const winSvg = await winSvgRes.text();
  assert.match(winSvg, /^<svg /);
  assert.match(winSvg, /Windows: CN 2612041347 · INTL 2612041335/);
  assert.match(winSvg, /#2ea44f/);

  const andRes = await handleRequest(new Request("https://proxy.example.com/badge/android"), ENV, fakeFetch);
  assert.equal(andRes.status, 200);
  assert.deepEqual(await andRes.json(), {
    schemaVersion: 1,
    label: "Android",
    message: "CN 2612041346 · INTL 2612041333",
    color: "brightgreen",
    cacheSeconds: 300,
  });

  const iosRes = await handleRequest(new Request("https://proxy.example.com/badge/ios"), ENV, fakeFetch);
  assert.equal(iosRes.status, 200);
  assert.deepEqual(await iosRes.json(), {
    schemaVersion: 1,
    label: "iOS",
    message: "202612150835",
    color: "brightgreen",
    cacheSeconds: 300,
  });

  const unavailableRes = await handleRequest(
    new Request("https://proxy.example.com/badge/ios.svg"),
    ENV,
    async () => new Response("Not Found", { status: 404 }),
  );
  assert.equal(unavailableRes.status, 200);
  const unavailableSvg = await unavailableRes.text();
  assert.match(unavailableSvg, /iOS: unavailable/);
  assert.match(unavailableSvg, /#9f9f9f/);

  const headRes = await handleRequest(
    new Request("https://proxy.example.com/badge/win.svg", { method: "HEAD" }),
    ENV,
    fakeFetch,
  );
  assert.equal(headRes.status, 200);
  assert.equal(headRes.body, null);
  assert.match(headRes.headers.get("content-type"), /image\/svg\+xml/);

  const unknownRes = await handleRequest(new Request("https://proxy.example.com/badge/linux.svg"), ENV, fakeFetch);
  assert.equal(unknownRes.status, 404);
  assert.equal(calls.length, 6);
});

test("rewritten /releases/<id>/patch paths remain compatible with Worker during R2 custom domain cutover", async () => {
  const res = await handleRequest(
    new Request("https://proxy.example.com/releases/202612231200-a1b2c3d4e5f6/patch/win/ss_win.mani"),
    ENV,
  );
  // Missing PATCH_BUCKET yields 503 (meaning the route matched serveR2Patch instead of 404).
  assert.equal(res.status, 503);
});

test("llm.txt and llms.txt serve Mainland China app download guidance without upstream calls or credential leaks", async () => {
  let upstreamCalls = 0;
  const fakeFetch = async () => {
    upstreamCalls++;
    throw new Error("should not call upstream for llm.txt");
  };
  const env = {
    ...ENV,
    CNB_TOKEN: "secret-cnb-token",
    GITHUB_TOKEN: "secret-gh-token",
    WINDOWS_HELPER_TAG: "win-v2",
    ANDROID_HELPER_TAG: "and-v2",
  };

  const llmRes = await handleRequest(new Request("https://proxy.example.com/llm.txt"), env, fakeFetch);
  const llmsRes = await handleRequest(new Request("https://proxy.example.com/llms.txt"), env, fakeFetch);
  const headRes = await handleRequest(new Request("https://proxy.example.com/llm.txt", { method: "HEAD" }), env, fakeFetch);

  assert.equal(llmRes.status, 200);
  assert.equal(llmsRes.status, 200);
  assert.equal(headRes.status, 200);
  assert.equal(headRes.body, null);
  assert.match(llmRes.headers.get("content-type"), /text\/plain; charset=utf-8/i);
  assert.equal(upstreamCalls, 0);

  const text = await llmRes.text();
  assert.equal(text, await llmsRes.text());
  assert.match(text, /中国大陆/);
  assert.match(text, /Cloudflare/);
  assert.match(text, /429/);
  assert.match(text, /https:\/\/proxy\.example\.com\/patch/);
  assert.match(text, /https:\/\/proxy\.example\.com\/cnb\/patch/);
  assert.match(
    text,
    /https:\/\/cnb\.cool\/undefined-ux\/stellasora-cn-uncensor\/-\/releases\/download\/win-v2\/stella-helper\.exe/,
  );
  assert.match(
    text,
    /https:\/\/github\.com\/undefined-ux\/stellasora-cn-uncensor\/releases\/download\/win-v2\/stella-helper\.exe/,
  );
  assert.match(
    text,
    /https:\/\/cnb\.cool\/undefined-ux\/stellasora-cn-uncensor\/-\/releases\/download\/and-v2\/stella-helper-android\.apk/,
  );
  assert.match(
    text,
    /https:\/\/github\.com\/undefined-ux\/stellasora-cn-uncensor\/releases\/download\/and-v2\/stella-helper-android\.apk/,
  );
  assert.doesNotMatch(text, /secret-cnb-token|secret-gh-token/);
});
