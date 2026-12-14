import test from "node:test";
import assert from "node:assert/strict";
import { appendNameQuery, handleRequest, parseLfsPointer, parsePatchRoute } from "../src/index.js";

const ENV = {
  CNB_BASE_URL: "https://cnb.cool",
  CNB_REPO: "undefined-ux/stellasora-cn-uncensor",
  CNB_BRANCH: "main",
};

const SAMPLE_SHA = "4d74b7bb3a5543476a7c9ad87d7a7c81a1a265f24019eb6bcade049312b3cf9a";
const SAMPLE_POINTER = [
  "version https://git-lfs.github.com/spec/v1",
  `oid sha256:${SAMPLE_SHA}`,
  "size 3725160",
  "",
].join("\n");

test("homepage renders branch versions and latest build without leaking credentials", async () => {
  const calls = [];
  const env = { ...ENV, CNB_BRANCH: "release/v2", CNB_TOKEN: "private-secret" };
  const page = await handleRequest(new Request("https://proxy.example.com/"), env, async (url, init) => {
    calls.push([url, init.headers?.Authorization]);
    if (url.includes("/-/build/logs")) {
      const pipelines = [{ sourceRef: "main", status: "error" }, { sourceRef: "release/v2", status: "success" }];
      return new Response(`<script id="__NEXT_DATA__" type="application/json">${JSON.stringify({ props: { pageProps: { pipelines } } })}</script>`);
    }
    if (url.endsWith("ss_ios.mani")) throw new Error("timeout");
    if (url.endsWith("ss_and.mani")) return new Response("$RES_VER:<script>bad</script>");
    return new Response("$RES_VER:2610161421\r\n$CLIENT_VER:2.0.0\r\n");
  });
  const html = await page.text();
  assert.match(page.headers.get("content-type"), /text\/html/);
  assert.match(html, /构建成功/);
  assert.match(html, /2610161421/);
  assert.match(html, /2\.0\.0/);
  assert.equal(html.match(/暂不可用/g).length, 2);
  assert.doesNotMatch(html, /private-secret|<script>/);
  assert.deepEqual(calls.filter(([, auth]) => !auth), [
    ["https://cnb.cool/undefined-ux/stellasora-cn-uncensor/-/build/logs?sourceRef=release%2Fv2", undefined],
  ]);
  assert.equal(calls.filter(([url]) => url.includes("/raw/release%2Fv2/")).length, 3);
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
    repoPath: "patch/win/ss_win.mani",
    isManifest: true,
  });
  assert.deepEqual(parsePatchRoute("/patch/and/char_2d_10801.unity3d"), {
    platform: "and",
    filename: "char_2d_10801.unity3d",
    repoPath: "patch/and/char_2d_10801.unity3d",
    isManifest: false,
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

test("manifest route returns 302 directly to CNB raw URL", async () => {
  let called = false;
  const fakeFetch = async () => {
    called = true;
    throw new Error("should not fetch upstream for .mani");
  };
  const res = await handleRequest(
    new Request("https://proxy.example.com/patch/win/ss_win.mani"),
    ENV,
    fakeFetch,
  );
  assert.equal(called, false);
  assert.equal(res.status, 302);
  assert.equal(
    res.headers.get("Location"),
    "https://cnb.cool/undefined-ux/stellasora-cn-uncensor/-/git/raw/main/patch/win/ss_win.mani",
  );
  assert.equal(res.headers.get("Cache-Control"), "no-store");
});

test("unity3d route parses LFS pointer SHA256 and 302 redirects to LFS download href", async () => {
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
    new Request("https://proxy.example.com/patch/win/char_2d_10801.unity3d"),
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
    new Request("https://proxy.example.com/patch/and/char_2d_10801.unity3d"),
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
    new Request("https://proxy.example.com/patch/win/missing.unity3d"),
    ENV,
    fakeFetch,
  );
  assert.equal(notFound.status, 404);

  const methodNotAllowed = await handleRequest(
    new Request("https://proxy.example.com/patch/win/ss_win.mani", { method: "POST" }),
    ENV,
    fakeFetch,
  );
  assert.equal(methodNotAllowed.status, 405);
});
