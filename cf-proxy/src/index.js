import { llmTxtResponse } from "./llm.js";
import { badgeResponse, statusPage } from "./status.js";
import { serveR2Patch } from "./r2.js";
export { PatchCheckScheduler } from "./scheduler.js";

const ROUTE_RE = /^\/patch\/(win|and|ios)\/([A-Za-z0-9._-]+)$/;
const RELEASE_PREFIX_RE = /^\/releases\/[0-9]{12}-[0-9a-f]{12}(?=\/(?:r2\/)?patch\/)/;
const BADGE_ROUTE_RE = /^\/badge\/([A-Za-z]+)(\.svg)?$/;
const PLATFORM_DIR = {
  win: "win",
  and: "android",
  ios: "ios",
};
const LFS_VERSION_RE = /^version https:\/\/git-lfs\.github\.com\/spec\/v1$/m;
const LFS_OID_RE = /^oid sha256:([0-9a-f]{64})$/m;
const LFS_SIZE_RE = /^size (\d+)$/m;

/**
 * Parse a patch route like `/patch/win/ss_win.mani` or `/patch/and/icon-0.unity3d`.
 * Returns null if the route is invalid or attempts path traversal.
 */
export function parsePatchRoute(pathname) {
  const match = ROUTE_RE.exec(pathname);
  if (!match) return null;
  const [, platform, filename] = match;
  if (filename === "." || filename === ".." || filename.includes("..")) {
    return null;
  }
  return {
    platform,
    filename,
    repoPath: `${PLATFORM_DIR[platform]}/${filename}`,
    isManifest: filename.endsWith(".mani"),
  };
}

/**
 * Parse a standard Git LFS pointer text into `{ sha256, size }`, or null if not a pointer.
 */
export function parseLfsPointer(text) {
  if (!text || text.length > 1024) return null;
  const normalized = text.replace(/\r\n/g, "\n").trim();
  if (!LFS_VERSION_RE.test(normalized)) return null;
  const oidMatch = LFS_OID_RE.exec(normalized);
  const sizeMatch = LFS_SIZE_RE.exec(normalized);
  if (!oidMatch || !sizeMatch) return null;
  return {
    sha256: oidMatch[1],
    size: Number.parseInt(sizeMatch[1], 10),
  };
}

function repoUrl(env) {
  const base = (env.CNB_BASE_URL || "https://cnb.cool").replace(/\/+$/, "");
  const repo = env.CNB_REPO || "undefined-ux/stellasora-cn-uncensor";
  return `${base}/${repo}`;
}

function buildRawUrl(env, repoPath) {
  const branch = env.CNB_BRANCH || "patch";
  return `${repoUrl(env)}/-/git/raw/${encodeURIComponent(branch)}/${repoPath}`;
}

export function appendNameQuery(rawHref, filename) {
  try {
    const parsed = new URL(rawHref);
    const hasPresign =
      parsed.searchParams.has("q-signature") ||
      parsed.searchParams.has("X-Amz-Signature") ||
      parsed.searchParams.has("Signature");
    if (!hasPresign && !parsed.searchParams.has("name")) {
      parsed.searchParams.set("name", filename);
    }
    return parsed.toString();
  } catch {
    return rawHref;
  }
}

function buildAuthHeader(env) {
  if (!env.CNB_TOKEN) return null;
  return `Basic ${btoa(`cnb:${env.CNB_TOKEN}`)}`;
}

function redirect302(location, extraHeaders = {}) {
  return new Response(null, {
    status: 302,
    headers: {
      Location: location,
      ...extraHeaders,
    },
  });
}

function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8" },
  });
}

function parsePositiveInt(value, fallback) {
  const n = Number.parseInt(String(value ?? ""), 10);
  return Number.isFinite(n) && n > 0 ? n : fallback;
}

async function getEdgeCache() {
  return typeof caches !== "undefined" && caches.default ? caches.default : null;
}

async function fetchLfsPointer(env, route, fetchImpl) {
  const rawUrl = buildRawUrl(env, route.repoPath);
  const cache = await getEdgeCache();
  const cacheKey = new Request(`https://cache.internal/pointer/${encodeURIComponent(rawUrl)}`);
  const pointerTtl = parsePositiveInt(env.POINTER_CACHE_TTL, 300);

  if (cache) {
    const cached = await cache.match(cacheKey);
    if (cached) {
      return await cached.json();
    }
  }

  const headers = {};
  const auth = buildAuthHeader(env);
  if (auth) headers.Authorization = auth;

  const res = await fetchImpl(rawUrl, {
    method: "GET",
    headers,
    redirect: "manual",
  });

  if (res.status >= 300 && res.status < 400) {
    const loc = res.headers.get("Location");
    if (loc) {
      return { kind: "redirect", location: loc };
    }
  }

  if (res.status === 404) {
    return { kind: "not_found" };
  }

  if (!res.ok) {
    return { kind: "error", status: res.status, message: `Upstream raw fetch failed (${res.status})` };
  }

  const contentLength = Number.parseInt(res.headers.get("Content-Length") || "", 10);
  if (Number.isFinite(contentLength) && contentLength > 1024) {
    // Upstream returned the raw binary directly rather than a small LFS pointer.
    return { kind: "redirect", location: rawUrl };
  }

  const text = await res.text();
  const pointer = parseLfsPointer(text);
  if (!pointer) {
    return { kind: "redirect", location: rawUrl };
  }

  const result = { kind: "pointer", sha256: pointer.sha256, size: pointer.size };
  if (cache && pointerTtl > 0) {
    await cache.put(
      cacheKey,
      new Response(JSON.stringify(result), {
        headers: {
          "Content-Type": "application/json",
          "Cache-Control": `public, max-age=${pointerTtl}`,
        },
      }),
    );
  }
  return result;
}

async function resolveLfsDownloadUrl(env, route, pointer, fetchImpl) {
  const base = (env.CNB_BASE_URL || "https://cnb.cool").replace(/\/+$/, "");
  const repo = env.CNB_REPO || "undefined-ux/stellasora-cn-uncensor";
  const branch = env.CNB_BRANCH || "patch";

  if (env.LFS_DIRECT_URL_TEMPLATE) {
    const directUrl = env.LFS_DIRECT_URL_TEMPLATE
      .replaceAll("{base}", base)
      .replaceAll("{repo}", repo)
      .replaceAll("{branch}", encodeURIComponent(branch))
      .replaceAll("{platform}", route.platform)
      .replaceAll("{filename}", encodeURIComponent(route.filename))
      .replaceAll("{sha256}", pointer.sha256)
      .replaceAll("{size}", String(pointer.size));
    return {
      ok: true,
      href: appendNameQuery(directUrl, route.filename),
      ttl: parsePositiveInt(env.LFS_URL_CACHE_TTL, 120),
    };
  }

  const cache = await getEdgeCache();
  const cacheKey = new Request(`https://cache.internal/lfs/${repo}/${pointer.sha256}`);
  const configuredTtl = parsePositiveInt(env.LFS_URL_CACHE_TTL, 120);

  if (cache) {
    const cached = await cache.match(cacheKey);
    if (cached) {
      const data = await cached.json();
      if (data?.href) return { ok: true, href: data.href, ttl: configuredTtl };
    }
  }

  const batchUrl = `${base}/${repo}.git/info/lfs/objects/batch`;
  const headers = {
    Accept: "application/vnd.git-lfs+json",
    "Content-Type": "application/vnd.git-lfs+json",
  };
  const auth = buildAuthHeader(env);
  if (auth) headers.Authorization = auth;

  const res = await fetchImpl(batchUrl, {
    method: "POST",
    headers,
    body: JSON.stringify({
      operation: "download",
      transfers: ["basic"],
      objects: [{ oid: pointer.sha256, size: pointer.size }],
    }),
  });

  if (!res.ok) {
    return { ok: false, status: 502, message: `LFS batch API failed (${res.status})` };
  }

  const payload = await res.json();
  const obj = payload?.objects?.[0];
  if (!obj) {
    return { ok: false, status: 502, message: "LFS batch API returned empty objects" };
  }
  if (obj.error) {
    const status = obj.error.code === 404 ? 404 : 502;
    return { ok: false, status, message: obj.error.message || "LFS object error" };
  }

  const download = obj.actions?.download;
  if (!download?.href) {
    return { ok: false, status: 502, message: "LFS batch API response missing download href" };
  }

  const expiresIn = Number.isFinite(download.expires_in) ? download.expires_in : configuredTtl;
  const effectiveTtl = Math.min(configuredTtl, Math.max(0, expiresIn - 30));

  if (cache && effectiveTtl > 0) {
    await cache.put(
      cacheKey,
      new Response(JSON.stringify({ href: download.href }), {
        headers: {
          "Content-Type": "application/json",
          "Cache-Control": `public, max-age=${effectiveTtl}`,
        },
      }),
    );
  }

  return { ok: true, href: download.href, ttl: effectiveTtl };
}

export async function handleRequest(request, env = {}, fetchImpl = fetch, ctx) {
  if (request.method !== "GET" && request.method !== "HEAD") {
    return jsonResponse({ error: "Method Not Allowed" }, 405);
  }

  const url = new URL(request.url);
  if (url.pathname === "/") {
    return statusPage(request, {
      fetchImpl,
      origin: url.origin,
      cnbRepoUrl: repoUrl(env),
      iosMitmTag: env.IOS_MITM_TAG || "ios-mitm",
      windowsHelperTag: env.WINDOWS_HELPER_TAG || "windows-helper",
      androidHelperTag: env.ANDROID_HELPER_TAG || "android-helper",
      githubRepo: env.GITHUB_REPO || "undefined-ux/stellasora-cn-uncensor",
      githubWorkflow: env.GITHUB_WORKFLOW || "build-patch.yml",
      githubToken: env.GITHUB_TOKEN || null,
      rawUrl: (path) => buildRawUrl(env, path),
      auth: buildAuthHeader(env),
    });
  }
  if (url.pathname === "/llm.txt" || url.pathname === "/llms.txt") {
    return llmTxtResponse(request, {
      origin: url.origin,
      cnbRepoUrl: repoUrl(env),
      githubRepo: env.GITHUB_REPO || "undefined-ux/stellasora-cn-uncensor",
      windowsHelperTag: env.WINDOWS_HELPER_TAG || "windows-helper",
      androidHelperTag: env.ANDROID_HELPER_TAG || "android-helper",
      iosMitmTag: env.IOS_MITM_TAG || "ios-mitm",
    });
  }
  if (url.pathname === "/health") {
    return jsonResponse({ ok: true, service: "stellasora-patch-proxy" }, 200);
  }

  const badgeMatch = BADGE_ROUTE_RE.exec(url.pathname);
  if (badgeMatch) {
    const res = await badgeResponse(request, badgeMatch[1], {
      fetchImpl,
      rawUrl: (path) => buildRawUrl(env, path),
      auth: buildAuthHeader(env),
      format: badgeMatch[2] ? "svg" : "json",
    });
    return res || jsonResponse({ error: "Not Found" }, 404);
  }

  const pathname = url.pathname.replace(RELEASE_PREFIX_RE, "");
  const useCnb = pathname.startsWith("/cnb/patch/");
  const patchPath = useCnb
    ? pathname.slice("/cnb".length)
    : pathname.startsWith("/r2/patch/")
      ? pathname.slice("/r2".length)
      : pathname;
  const route = parsePatchRoute(patchPath);
  if (!route) {
    return jsonResponse({ error: "Not Found" }, 404);
  }
  if (!useCnb) {
    return serveR2Patch(request, route, env.PATCH_BUCKET, ctx);
  }

  if (route.isManifest) {
    return redirect302(buildRawUrl(env, route.repoPath), {
      "Cache-Control": "no-store",
    });
  }

  const pointerResult = await fetchLfsPointer(env, route, fetchImpl);
  if (pointerResult.kind === "not_found") {
    return jsonResponse({ error: "Patch file not found" }, 404);
  }
  if (pointerResult.kind === "redirect") {
    return redirect302(appendNameQuery(pointerResult.location, route.filename), {
      "Cache-Control": "private, max-age=60",
    });
  }
  if (pointerResult.kind === "error") {
    return jsonResponse({ error: pointerResult.message }, 502);
  }

  const lfsResult = await resolveLfsDownloadUrl(env, route, pointerResult, fetchImpl);
  if (!lfsResult.ok) {
    return jsonResponse({ error: lfsResult.message }, lfsResult.status);
  }

  return redirect302(appendNameQuery(lfsResult.href, route.filename), {
    "X-LFS-SHA256": pointerResult.sha256,
    "Cache-Control": `private, max-age=${Math.min(60, lfsResult.ttl || 60)}`,
  });
}

export default {
  async scheduled(_controller, env) {
    if (!env.PATCH_CHECK_TOKEN) {
      throw new Error("PATCH_CHECK_TOKEN is required to schedule patch checks");
    }
    const scheduler = env.PATCH_CHECK_SCHEDULER;
    const stub = scheduler.get(scheduler.idFromName("patch-check"));
    const response = await stub.fetch("https://scheduler.internal/ensure-alarm");
    if (!response.ok) throw new Error(`Failed to initialize patch check alarm (${response.status})`);
  },

  fetch(request, env, ctx) {
    return handleRequest(request, env, fetch, ctx);
  },
};
