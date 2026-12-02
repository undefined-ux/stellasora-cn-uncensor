/**
 * Ultra-lightweight Zero-CPU Cloudflare Worker Router for Stella Sora CN Uncensor.
 *
 * Design ("storage over CPU time"):
 * - GitHub Actions pre-renders ALL full `.unity3d` patches, rewritten `/meta/{plat}.html`,
 *   rewritten `ss_{plat}.mani` / `p_*_m.*` manifests, and a tiny `worker-manifest.json`
 *   lookup table (no diff patching on Worker!).
 * - Supports TWO storage backends (zero-CPU streaming, Range/206/HEAD/ETag):
 *     1. Optional Cloudflare R2 (`PATCH_BUCKET` binding) when enabled
 *     2. Free GitHub Releases origin (`ASSETS_BASE_URL`, e.g. `worker-and-latest` release)
 *        cached & streamed at Cloudflare edge (zero credit card / zero R2 needed!)
 * - Unmodified official CN assets immediately `302` redirect to CN official CDN.
 */

export interface Env {
  PATCH_BUCKET?: R2Bucket;
  ASSETS_BASE_URL?: string;
  CN_CDN_BASE?: string;
  R2_PREFIX?: string;
  PASSTHROUGH_MODE?: string;
  CACHE_TTL_SECONDS?: string;
  GITHUB_REPO?: string;
}

export interface WorkerRouteEntry {
  r2Key: string;
  md5: string;
  size: number;
}

export interface WorkerManifest {
  schema: number;
  mode: string;
  platform: string;
  built_at_utc: string;
  cn: {
    gameVersion: string;
    baseResVer: string;
    latestResVer: string;
    patchCount: number;
    totalManifestAssets: number;
  };
  foreign: {
    region: string;
    gameVersion: string;
    baseResVer: string;
    latestResVer: string;
    patchCount: number;
    totalManifestAssets: number;
  };
  summary: {
    totalFullAssets: number;
    totalFullBytes: number;
    prerenderedManifests: number;
    metaIndexBytes: number;
  };
  manifests: string[];
  routes: Record<string, WorkerRouteEntry>;
}

const DEFAULT_CN_BASE = "https://nova-static.yostar.cn";
const DEFAULT_GITHUB_REPO = "undefined-ux/stellasora-cn-uncensor";
const SUPPORTED_PLATFORMS = new Set(["and", "win", "ios"]);
const FOLDER_HASH_RE = /^[0-9a-f]{32}$/;
const PATCH_NEW_ASSET_RE = /^p_(\d+)_[nN]\.(.+)$/;

interface CachedManifest {
  doc: WorkerManifest | null;
  manifestSet: Set<string>;
  source: string;
  loadedAt: number;
}

const manifestCache = new Map<string, CachedManifest>();

function normalizeBase(url: string | undefined, fallback: string): string {
  return (url && url.trim() ? url.trim() : fallback).replace(/\/+$/, "");
}

function getCacheTtlMs(env: Env): number {
  const sec = Number.parseInt(env.CACHE_TTL_SECONDS ?? "120", 10);
  return (Number.isFinite(sec) && sec > 0 ? sec : 120) * 1000;
}

function getPlatformPrefix(env: Env, platform: string): string {
  const root = (env.R2_PREFIX ?? "").replace(/^\/+|\/+$/g, "");
  return root ? `${root}/${platform}` : platform;
}

function getAssetsBaseUrl(env: Env, platform: string): string | null {
  const configured = env.ASSETS_BASE_URL?.trim();
  if (configured) {
    return configured.replace(/\/+$/, "").replace("{platform}", platform);
  }
  const repo = env.GITHUB_REPO?.trim() || DEFAULT_GITHUB_REPO;
  return `https://github.com/${repo}/releases/download/worker-${platform}-latest`;
}

async function loadWorkerManifest(env: Env, platform: string): Promise<CachedManifest> {
  const now = Date.now();
  const ttlMs = getCacheTtlMs(env);
  const cached = manifestCache.get(platform);
  if (cached && now - cached.loadedAt < ttlMs) {
    return cached;
  }

  // 1. Prefer R2 if bound
  if (env.PATCH_BUCKET) {
    const key = `${getPlatformPrefix(env, platform)}/worker-manifest.json`;
    const obj = await env.PATCH_BUCKET.get(key);
    if (obj) {
      const doc = (await obj.json()) as WorkerManifest;
      const entry: CachedManifest = {
        doc,
        manifestSet: new Set(doc.manifests ?? []),
        source: `r2://${key}`,
        loadedAt: now,
      };
      manifestCache.set(platform, entry);
      return entry;
    }
  }

  // 2. Fallback to GitHub Release flat static origin
  const assetsBase = getAssetsBaseUrl(env, platform);
  if (assetsBase) {
    const manifestUrl = `${assetsBase}/worker-manifest.json`;
    try {
      const resp = await fetch(manifestUrl, {
        headers: { "User-Agent": "stellasora-cf-router/2.1" },
        redirect: "follow",
        cf: { cacheEverything: true, cacheTtl: 60 },
      } as RequestInit);
      if (resp.ok) {
        const doc = (await resp.json()) as WorkerManifest;
        const entry: CachedManifest = {
          doc,
          manifestSet: new Set(doc.manifests ?? []),
          source: manifestUrl,
          loadedAt: now,
        };
        manifestCache.set(platform, entry);
        return entry;
      }
    } catch {
      // Fall through cleanly to CN CDN passthrough
    }
  }

  const empty: CachedManifest = {
    doc: null,
    manifestSet: new Set(),
    source: assetsBase ? `pending:${assetsBase}` : "none",
    loadedAt: now,
  };
  manifestCache.set(platform, empty);
  return empty;
}

export interface ParsedResourcePath {
  platform: string;
  filename: string;
  cnRelativePath: string;
}

export function parseResourcePath(pathname: string): ParsedResourcePath | null {
  const segments = pathname.split("/").filter(Boolean);
  let platform = "and";
  let offset = -1;

  if (segments.length >= 3 && segments[0] === "res" && SUPPORTED_PLATFORMS.has(segments[1])) {
    platform = segments[1];
    offset = 2;
  } else if (segments.length >= 2 && SUPPORTED_PLATFORMS.has(segments[0])) {
    platform = segments[0];
    offset = 1;
  } else if (segments.length === 3 && /^\d+$/.test(segments[0]) && FOLDER_HASH_RE.test(segments[1])) {
    platform = "and";
    offset = 0;
  } else {
    return null;
  }

  const rest = segments.slice(offset);
  let filename: string | null = null;
  if (rest.length === 1) {
    filename = rest[0];
  } else if (rest.length === 3 && /^\d+$/.test(rest[0]) && FOLDER_HASH_RE.test(rest[1])) {
    filename = rest[2];
  }

  if (!filename || filename.includes("/")) return null;
  return {
    platform,
    filename,
    cnRelativePath: `/res/${platform}/${rest.join("/")}`,
  };
}

function parseRangeHeader(
  rangeHeader: string,
  totalSize: number,
): { offset: number; length: number; end: number } | null {
  if (totalSize <= 0) return null;
  const trimmed = rangeHeader.trim();
  if (!trimmed.toLowerCase().startsWith("bytes=")) return null;
  const spec = trimmed.slice(6).split(",")[0].trim();
  const dash = spec.indexOf("-");
  if (dash < 0) return null;
  const startStr = spec.slice(0, dash).trim();
  const endStr = spec.slice(dash + 1).trim();

  if (!startStr) {
    const suffix = Number.parseInt(endStr, 10);
    if (!Number.isFinite(suffix) || suffix <= 0) return null;
    const offset = Math.max(0, totalSize - suffix);
    const end = totalSize - 1;
    return { offset, length: end - offset + 1, end };
  }

  const offset = Number.parseInt(startStr, 10);
  if (!Number.isFinite(offset) || offset < 0 || offset >= totalSize) return null;
  const end = endStr
    ? Math.min(Number.parseInt(endStr, 10), totalSize - 1)
    : totalSize - 1;
  if (!Number.isFinite(end) || end < offset) return null;
  return { offset, length: end - offset + 1, end };
}

async function serveR2Object(
  request: Request,
  bucket: R2Bucket,
  key: string,
  contentType: string,
  cacheControl: string,
  actionHeader: string,
  etag?: string,
): Promise<Response | null> {
  const baseHeaders: Record<string, string> = {
    "Content-Type": contentType,
    "Accept-Ranges": "bytes",
    "Cache-Control": cacheControl,
    "X-Router-Action": actionHeader,
  };
  if (etag) {
    baseHeaders["ETag"] = `"${etag}"`;
  }

  if (request.method === "HEAD") {
    const head = await bucket.head(key);
    if (!head) return null;
    return new Response(null, {
      status: 200,
      headers: { ...baseHeaders, "Content-Length": String(head.size) },
    });
  }

  const rangeHeader = request.headers.get("Range");
  if (rangeHeader) {
    const head = await bucket.head(key);
    if (!head) return null;
    const parsed = parseRangeHeader(rangeHeader, head.size);
    if (!parsed) {
      return new Response(null, {
        status: 416,
        headers: { "Content-Range": `bytes */${head.size}`, "Content-Length": "0" },
      });
    }
    const partial = await bucket.get(key, {
      range: { offset: parsed.offset, length: parsed.length },
    });
    if (!partial) return null;
    return new Response(partial.body, {
      status: 206,
      headers: {
        ...baseHeaders,
        "Content-Length": String(parsed.length),
        "Content-Range": `bytes ${parsed.offset}-${parsed.end}/${head.size}`,
      },
    });
  }

  const obj = await bucket.get(key);
  if (!obj) return null;
  return new Response(obj.body, {
    status: 200,
    headers: { ...baseHeaders, "Content-Length": String(obj.size) },
  });
}

async function serveRemoteAsset(
  request: Request,
  assetUrl: string,
  contentType: string,
  cacheControl: string,
  edgeCacheTtl: number,
  actionHeader: string,
  etag?: string,
): Promise<Response | null> {
  const reqHeaders = new Headers({ "User-Agent": "stellasora-cf-router/2.1" });
  const rangeHeader = request.headers.get("Range");
  if (rangeHeader) {
    reqHeaders.set("Range", rangeHeader);
  }
  const upstream = await fetch(assetUrl, {
    method: request.method,
    headers: reqHeaders,
    redirect: "follow",
    cf: rangeHeader ? undefined : { cacheEverything: true, cacheTtl: edgeCacheTtl },
  } as RequestInit);

  if (!upstream.ok && upstream.status !== 206) {
    return null;
  }

  const outHeaders = new Headers();
  outHeaders.set("Content-Type", contentType);
  outHeaders.set("Accept-Ranges", "bytes");
  outHeaders.set("Cache-Control", cacheControl);
  outHeaders.set("X-Router-Action", actionHeader);
  if (etag) {
    outHeaders.set("ETag", `"${etag}"`);
  }
  for (const h of ["Content-Length", "Content-Range"]) {
    const val = upstream.headers.get(h);
    if (val) outHeaders.set(h, val);
  }

  return new Response(request.method === "HEAD" ? null : upstream.body, {
    status: upstream.status,
    headers: outHeaders,
  });
}

async function passthroughChina(
  request: Request,
  targetUrl: string,
  mode: string,
  actionHeader: string,
): Promise<Response> {
  if (mode !== "proxy") {
    return new Response(null, {
      status: 302,
      headers: {
        Location: targetUrl,
        "Cache-Control": "no-store",
        "X-Router-Action": `${actionHeader}-redirect`,
      },
    });
  }

  const headers = new Headers({ "User-Agent": "stellasora-cf-router/2.1" });
  for (const h of ["Range", "If-Range", "If-None-Match", "If-Modified-Since"]) {
    const val = request.headers.get(h);
    if (val) headers.set(h, val);
  }

  const upstream = await fetch(targetUrl, {
    method: request.method,
    headers,
    redirect: "follow",
  });
  const outHeaders = new Headers(upstream.headers);
  outHeaders.set("X-Router-Action", `${actionHeader}-proxy`);
  return new Response(request.method === "HEAD" ? null : upstream.body, {
    status: upstream.status,
    statusText: upstream.statusText,
    headers: outHeaders,
  });
}

async function handleReleaseHelper(url: URL, env: Env, method: string): Promise<Response> {
  const repo = env.GITHUB_REPO?.trim() || DEFAULT_GITHUB_REPO;

  if (url.pathname === "/_router/releases/latest") {
    const apiResp = await fetch(`https://api.github.com/repos/${repo}/releases?per_page=20`, {
      headers: {
        "User-Agent": "stellasora-cf-router/2.1",
        Accept: "application/vnd.github+json",
      },
    });
    if (!apiResp.ok) {
      return Response.json({ error: `GitHub API HTTP ${apiResp.status}` }, { status: 502 });
    }
    const releases = (await apiResp.json()) as Array<{
      tag_name: string;
      name: string;
      published_at: string;
      draft: boolean;
      assets: Array<{ name: string; size: number }>;
    }>;
    const latestPatch = releases.find((r) => !r.draft && r.tag_name.startsWith("patch-and-")) ?? null;
    const latestApp = releases.find((r) => !r.draft && r.tag_name.startsWith("app-")) ?? null;
    const formatRelease = (rel: typeof latestPatch) =>
      rel
        ? {
            tag: rel.tag_name,
            name: rel.name,
            publishedAt: rel.published_at,
            assets: rel.assets.map((a) => ({
              name: a.name,
              size: a.size,
              proxyUrl: `${url.origin}/_router/download/${rel.tag_name}/${a.name}`,
            })),
          }
        : null;
    return Response.json(
      { repo, latestPatch: formatRelease(latestPatch), latestApp: formatRelease(latestApp) },
      { headers: { "Cache-Control": "public, max-age=120" } },
    );
  }

  const dlMatch = /^\/_router\/download\/([^/]+)\/([^/]+)$/.exec(url.pathname);
  if (dlMatch) {
    const [, tag, asset] = dlMatch;
    const ghUrl = `https://github.com/${repo}/releases/download/${encodeURIComponent(tag)}/${encodeURIComponent(asset)}`;
    const resp = await fetch(ghUrl, {
      method,
      headers: { "User-Agent": "stellasora-cf-router/2.1" },
      redirect: "follow",
    });
    const outHeaders = new Headers(resp.headers);
    outHeaders.set("X-Router-Action", "github-release-proxy");
    return new Response(method === "HEAD" ? null : resp.body, {
      status: resp.status,
      headers: outHeaders,
    });
  }

  return new Response("Not Found", { status: 404 });
}

export async function handleRequest(request: Request, env: Env): Promise<Response> {
  if (request.method !== "GET" && request.method !== "HEAD") {
    return new Response("Method Not Allowed", { status: 405 });
  }

  const url = new URL(request.url);
  const cnBase = normalizeBase(env.CN_CDN_BASE, DEFAULT_CN_BASE);
  const passthroughMode = (env.PASSTHROUGH_MODE ?? "redirect").toLowerCase();

  // 1. Health & diagnostic status
  if (url.pathname === "/" || url.pathname === "/health" || url.pathname === "/_router/status") {
    const loaded = await loadWorkerManifest(env, "and");
    return Response.json(
      {
        status: "ok",
        service: "stellasora-cn-uncensor-router",
        mode: "prerendered-full",
        ready: Boolean(loaded.doc),
        r2Bound: Boolean(env.PATCH_BUCKET),
        assetsSource: loaded.source,
        passthroughMode,
        builtAtUtc: loaded.doc?.built_at_utc ?? null,
        cn: loaded.doc?.cn ?? null,
        foreign: loaded.doc?.foreign ?? null,
        summary: loaded.doc?.summary ?? null,
      },
      { headers: { "Cache-Control": "no-store" } },
    );
  }

  if (url.pathname.startsWith("/_router/")) {
    return handleReleaseHelper(url, env, request.method);
  }

  // 2. Pre-rendered `/meta/{and,win,ios}.html` (0 ms crypto!)
  const metaMatch = /^\/meta\/(and|win|ios)\.html$/.exec(url.pathname);
  if (metaMatch) {
    const platform = metaMatch[1];
    if (env.PATCH_BUCKET) {
      const key = `${getPlatformPrefix(env, platform)}/meta/${platform}.html`;
      const r2Resp = await serveR2Object(
        request,
        env.PATCH_BUCKET,
        key,
        "application/octet-stream",
        "public, max-age=60",
        "r2-prerendered-meta",
      );
      if (r2Resp) return r2Resp;
    }
    const assetsBase = getAssetsBaseUrl(env, platform);
    if (assetsBase) {
      const ghResp = await serveRemoteAsset(
        request,
        `${assetsBase}/meta--${platform}.html`,
        "application/octet-stream",
        "public, max-age=60",
        60,
        "origin-prerendered-meta",
      );
      if (ghResp) return ghResp;
    }
    return passthroughChina(request, `${cnBase}/meta/${platform}.html${url.search}`, passthroughMode, "cn-meta-fallback");
  }

  // 3. `/res/{plat}/...`, `/{plat}/...`, or `/<ver>/<hash>/<file>`
  const parsed = parseResourcePath(url.pathname);
  if (!parsed) {
    return new Response("Not Found", { status: 404 });
  }

  const { platform, filename, cnRelativePath } = parsed;
  const cnUrl = `${cnBase}${cnRelativePath}${url.search}`;
  const loaded = await loadWorkerManifest(env, platform);
  const prefix = getPlatformPrefix(env, platform);
  const assetsBase = getAssetsBaseUrl(env, platform);

  // 3a. Pre-rendered manifest (`ss_{plat}.mani`, `ss_{plat}_add.mani`, `p_k_m.*`)
  if (loaded.manifestSet.has(filename)) {
    if (env.PATCH_BUCKET) {
      const r2Resp = await serveR2Object(
        request,
        env.PATCH_BUCKET,
        `${prefix}/manifests/${filename}`,
        "text/plain; charset=utf-8",
        "public, max-age=60",
        "r2-prerendered-manifest",
      );
      if (r2Resp) return r2Resp;
    }
    if (assetsBase) {
      const ghResp = await serveRemoteAsset(
        request,
        `${assetsBase}/manifest--${encodeURIComponent(filename)}`,
        "text/plain; charset=utf-8",
        "public, max-age=60",
        60,
        "origin-prerendered-manifest",
      );
      if (ghResp) return ghResp;
    }
  }

  // 3b. Full uncensored `.unity3d` bundle (also map `p_k_n.<name>` -> `<name>`)
  const patchNewMatch = PATCH_NEW_ASSET_RE.exec(filename);
  const routeKey = patchNewMatch ? patchNewMatch[2] : filename;
  const route = loaded.doc?.routes?.[routeKey];
  if (route) {
    if (env.PATCH_BUCKET) {
      const r2Resp = await serveR2Object(
        request,
        env.PATCH_BUCKET,
        `${prefix}/${route.r2Key.replace(/^\/+/, "")}`,
        "application/octet-stream",
        "public, max-age=3600",
        "r2-full-patch",
        route.md5,
      );
      if (r2Resp) return r2Resp;
    }
    if (assetsBase) {
      const ghResp = await serveRemoteAsset(
        request,
        `${assetsBase}/${encodeURIComponent(routeKey)}`,
        "application/octet-stream",
        "public, max-age=3600",
        3600,
        "origin-full-patch",
        route.md5,
      );
      if (ghResp) return ghResp;
    }
  }

  // 3c. Unmodified official asset -> instant 302 redirect (or proxy) to CN CDN
  return passthroughChina(request, cnUrl, passthroughMode, "cn-passthrough");
}

export function resetCachesForTest(): void {
  manifestCache.clear();
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    try {
      return await handleRequest(request, env);
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      return Response.json(
        { error: "router_error", message },
        { status: 502, headers: { "Cache-Control": "no-store" } },
      );
    }
  },
};
