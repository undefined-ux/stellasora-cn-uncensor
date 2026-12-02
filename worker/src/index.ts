/**
 * Cloudflare Worker Router for Stella Sora CN Uncensor.
 *
 * Capabilities:
 * - Rewrites `/meta/{and,win,ios}.html` (AES-128-CBC + Protobuf) and `ss_*.mani` / `p_*_m.*` manifests
 * - Serves `local` uncensored `.unity3d` overlays directly from Cloudflare R2 with HTTP Range/HEAD/ETag
 * - Proxies or redirects `alias` assets to International CDN with automatic CN CDN 404 fallback
 * - Proxies or redirects all non-routed assets to CN official CDN
 * - Exposes `/health`, `/_router/status`, and `/_router/releases/*` helper endpoints
 */

import { CN_INDEX_KEY, decodeCdnIndex, encodeCdnIndex } from "./cdn-index.ts";
import {
  buildUpdatedIndexEntries,
  isPatchManifest,
  isRouteUsable,
  matchPatchNewAsset,
  parseManifestMd5s,
  parsePatchVer,
  renderManifestText,
  type ProxyRouteItem,
  type ProxyRoutesDocument,
  type SnapshotState,
} from "./manifest.ts";

export interface Env {
  PATCH_BUCKET?: R2Bucket;
  CN_CDN_BASE?: string;
  INTL_CDN_BASE?: string;
  R2_PREFIX?: string;
  ROUTES_JSON_URL?: string;
  ALIAS_MODE?: string;
  PASSTHROUGH_MODE?: string;
  CACHE_TTL_SECONDS?: string;
  GITHUB_REPO?: string;
}

const DEFAULT_CN_BASE = "https://nova-static.yostar.cn";
const DEFAULT_INTL_BASE = "https://nova-static.stargazer-games.com";
const DEFAULT_GITHUB_REPO = "undefined-ux/stellasora-cn-uncensor";
const FOLDER_HASH_RE = /^[0-9a-f]{32}$/;

const PLATFORM_MANIFESTS: Record<string, [string, string]> = {
  and: ["ss_and.mani", "ss_and_add.mani"],
  win: ["ss_win.mani", "ss_win_add.mani"],
  ios: ["ss_ios.mani", "ss_ios_add.mani"],
};

interface CachedRoutes {
  doc: ProxyRoutesDocument | null;
  source: string;
  loadedAt: number;
}

const snapshotCache = new Map<string, SnapshotState>();
let routesCache: CachedRoutes | null = null;

function getCacheTtlMs(env: Env): number {
  const sec = Number.parseInt(env.CACHE_TTL_SECONDS ?? "180", 10);
  return (Number.isFinite(sec) && sec > 0 ? sec : 180) * 1000;
}

function normalizeBase(url: string | undefined, fallback: string): string {
  return (url && url.trim() ? url.trim() : fallback).replace(/\/+$/, "");
}

function getR2Prefix(env: Env, platform: string): string {
  const configured = (env.R2_PREFIX ?? "").replace(/^\/+|\/+$/g, "");
  return configured || platform;
}

async function loadRoutesDocument(env: Env, platform: string): Promise<CachedRoutes> {
  const now = Date.now();
  const ttlMs = getCacheTtlMs(env);
  if (routesCache && now - routesCache.loadedAt < ttlMs) {
    return routesCache;
  }

  const prefix = getR2Prefix(env, platform);
  if (env.PATCH_BUCKET) {
    const key = `${prefix}/proxy-routes.json`;
    const obj = await env.PATCH_BUCKET.get(key);
    if (obj) {
      const doc = (await obj.json()) as ProxyRoutesDocument;
      routesCache = { doc, source: `r2://${key}`, loadedAt: now };
      return routesCache;
    }
  }

  if (env.ROUTES_JSON_URL) {
    const resp = await fetch(env.ROUTES_JSON_URL, {
      headers: { "User-Agent": "stellasora-cf-router/1.0" },
    });
    if (resp.ok) {
      const doc = (await resp.json()) as ProxyRoutesDocument;
      routesCache = { doc, source: env.ROUTES_JSON_URL, loadedAt: now };
      return routesCache;
    }
  }

  routesCache = { doc: null, source: "none", loadedAt: now };
  return routesCache;
}

async function fetchText(url: string): Promise<string> {
  const resp = await fetch(url, { headers: { "User-Agent": "stellasora-cf-router/1.0" } });
  if (!resp.ok) {
    throw new Error(`Upstream HTTP ${resp.status} for ${url}`);
  }
  return resp.text();
}

async function loadSnapshot(env: Env, platform: string): Promise<SnapshotState> {
  const now = Date.now();
  const ttlMs = getCacheTtlMs(env);
  const cached = snapshotCache.get(platform);
  if (cached && now - cached.createdAt < ttlMs) {
    return cached;
  }

  const [mainManifestName, addManifestName] = PLATFORM_MANIFESTS[platform] ?? PLATFORM_MANIFESTS.and;
  const cnBase = normalizeBase(env.CN_CDN_BASE, DEFAULT_CN_BASE);

  const metaResp = await fetch(`${cnBase}/meta/${platform}.html`, {
    headers: { "User-Agent": "stellasora-cf-router/1.0" },
  });
  if (!metaResp.ok) {
    throw new Error(`Failed to fetch CN /meta/${platform}.html: HTTP ${metaResp.status}`);
  }
  const encrypted = new Uint8Array(await metaResp.arrayBuffer());
  const chinaIndex = await decodeCdnIndex(encrypted, CN_INDEX_KEY);

  const manifestUrl = (name: string): string => {
    const entry = chinaIndex.get(name);
    if (!entry) throw new Error(`CN index missing ${name}`);
    return `${cnBase}/res/${platform}/${entry.folder}/${name}`;
  };

  const [mainText, addText] = await Promise.all([
    fetchText(manifestUrl(mainManifestName)),
    chinaIndex.has(addManifestName) ? fetchText(manifestUrl(addManifestName)) : Promise.resolve(""),
  ]);

  const manifests = new Map<string, string>();
  manifests.set(mainManifestName, mainText);
  if (addText) manifests.set(addManifestName, addText);

  const latestChinaMd5 = parseManifestMd5s(mainText);
  if (addText) {
    for (const [k, v] of parseManifestMd5s(addText)) {
      latestChinaMd5.set(k, v);
    }
  }

  const patchVer = parsePatchVer(mainText);
  if (patchVer > 0) {
    const patchNames: string[] = [];
    for (let k = 1; k <= patchVer; k++) {
      const pName = `p_${k}_m.${mainManifestName}`;
      if (chinaIndex.has(pName)) patchNames.push(pName);
    }
    const fetched = await Promise.all(
      patchNames.map(async (pName) => [pName, await fetchText(manifestUrl(pName))] as const),
    );
    for (const [pName, text] of fetched) {
      manifests.set(pName, text);
    }
    const latestPatch = manifests.get(`p_${patchVer}_m.${mainManifestName}`);
    if (latestPatch) {
      for (const [k, v] of parseManifestMd5s(latestPatch)) {
        latestChinaMd5.set(k, v);
      }
    }
  }

  const snap: SnapshotState = {
    platform,
    mainManifestName,
    addManifestName,
    chinaIndex,
    manifests,
    latestChinaMd5,
    patchVer,
    createdAt: now,
  };
  snapshotCache.set(platform, snap);
  return snap;
}

export function extractRequestTarget(pathname: string): { platform: string; filename: string } | null {
  const segments = pathname.split("/").filter(Boolean);
  let platform = "and";
  let offset = -1;

  if (segments.length >= 3 && segments[0] === "res" && segments[1] in PLATFORM_MANIFESTS) {
    platform = segments[1];
    offset = 2;
  } else if (segments.length >= 2 && segments[0] in PLATFORM_MANIFESTS) {
    platform = segments[0];
    offset = 1;
  } else if (segments.length === 3 && /^\d+$/.test(segments[0]) && FOLDER_HASH_RE.test(segments[1])) {
    platform = "and";
    offset = 0;
  } else {
    return null;
  }

  const rest = segments.length - offset;
  let filename: string | null = null;
  if (rest === 1) {
    filename = segments[offset];
  } else if (rest === 3 && /^\d+$/.test(segments[offset]) && FOLDER_HASH_RE.test(segments[offset + 1])) {
    filename = segments[offset + 2];
  }

  if (!filename || filename.includes("/")) return null;
  return { platform, filename };
}

function buildChinaUrl(
  cnBase: string,
  platform: string,
  filename: string,
  snapshot: SnapshotState,
  search: string,
): string {
  const entry = snapshot.chinaIndex.get(filename);
  const path = entry
    ? `/res/${platform}/${entry.folder}/${filename}`
    : `/res/${platform}/${filename}`;
  return `${cnBase}${path}${search}`;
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

async function serveFromR2(
  request: Request,
  env: Env,
  platform: string,
  route: ProxyRouteItem,
): Promise<Response | null> {
  if (!env.PATCH_BUCKET) return null;
  const prefix = getR2Prefix(env, platform);
  const relPath = (route.target.localPath ?? route.proxyTarget).replace(/^\/+/, "");
  const key = `${prefix}/${relPath}`;

  const rangeHeader = request.headers.get("Range");
  if (request.method === "HEAD") {
    const head = await env.PATCH_BUCKET.head(key);
    if (!head) return null;
    return new Response(null, {
      status: 200,
      headers: {
        "Content-Type": "application/octet-stream",
        "Content-Length": String(head.size),
        "Accept-Ranges": "bytes",
        "ETag": `"${route.target.md5}"`,
        "Cache-Control": "public, max-age=3600",
        "X-Router-Action": "r2-local",
      },
    });
  }

  if (rangeHeader) {
    const head = await env.PATCH_BUCKET.head(key);
    if (!head) return null;
    const parsed = parseRangeHeader(rangeHeader, head.size);
    if (!parsed) {
      return new Response(null, {
        status: 416,
        headers: {
          "Content-Range": `bytes */${head.size}`,
          "Content-Length": "0",
        },
      });
    }
    const partial = await env.PATCH_BUCKET.get(key, {
      range: { offset: parsed.offset, length: parsed.length },
    });
    if (!partial) return null;
    return new Response(partial.body, {
      status: 206,
      headers: {
        "Content-Type": "application/octet-stream",
        "Content-Length": String(parsed.length),
        "Content-Range": `bytes ${parsed.offset}-${parsed.end}/${head.size}`,
        "Accept-Ranges": "bytes",
        "ETag": `"${route.target.md5}"`,
        "Cache-Control": "public, max-age=3600",
        "X-Router-Action": "r2-local",
      },
    });
  }

  const obj = await env.PATCH_BUCKET.get(key);
  if (!obj) return null;
  return new Response(obj.body, {
    status: 200,
    headers: {
      "Content-Type": "application/octet-stream",
      "Content-Length": String(obj.size),
      "Accept-Ranges": "bytes",
      "ETag": `"${route.target.md5}"`,
      "Cache-Control": "public, max-age=3600",
      "X-Router-Action": "r2-local",
    },
  });
}

async function forwardUpstream(
  request: Request,
  targetUrl: string,
  mode: string,
  actionHeader: string,
): Promise<Response> {
  if (mode === "redirect") {
    return new Response(null, {
      status: 302,
      headers: {
        Location: targetUrl,
        "Cache-Control": "no-store",
        "X-Router-Action": `${actionHeader}-redirect`,
      },
    });
  }

  const headers = new Headers();
  for (const h of ["Range", "If-Range", "If-None-Match", "If-Modified-Since"]) {
    const val = request.headers.get(h);
    if (val) headers.set(h, val);
  }
  headers.set("User-Agent", "stellasora-cf-router/1.0");

  const upstreamResp = await fetch(targetUrl, {
    method: request.method,
    headers,
    redirect: "follow",
  });

  const outHeaders = new Headers(upstreamResp.headers);
  outHeaders.set("X-Router-Action", `${actionHeader}-proxy`);
  return new Response(request.method === "HEAD" ? null : upstreamResp.body, {
    status: upstreamResp.status,
    statusText: upstreamResp.statusText,
    headers: outHeaders,
  });
}

async function handleReleaseHelper(url: URL, env: Env, method: string): Promise<Response> {
  const repo = env.GITHUB_REPO?.trim() || DEFAULT_GITHUB_REPO;

  if (url.pathname === "/_router/releases/latest") {
    const apiResp = await fetch(`https://api.github.com/repos/${repo}/releases?per_page=20`, {
      headers: {
        "User-Agent": "stellasora-cf-router/1.0",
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
      assets: Array<{ name: string; size: number; browser_download_url: string }>;
    }>;
    const latestPatch = releases.find((r) => !r.draft && r.tag_name.startsWith("patch-and-")) ?? null;
    const latestApp = releases.find((r) => !r.draft && r.tag_name.startsWith("app-")) ?? null;
    return Response.json(
      {
        repo,
        latestPatch: latestPatch
          ? {
              tag: latestPatch.tag_name,
              name: latestPatch.name,
              publishedAt: latestPatch.published_at,
              assets: latestPatch.assets.map((a) => ({
                name: a.name,
                size: a.size,
                proxyUrl: `${url.origin}/_router/download/${latestPatch.tag_name}/${a.name}`,
              })),
            }
          : null,
        latestApp: latestApp
          ? {
              tag: latestApp.tag_name,
              name: latestApp.name,
              publishedAt: latestApp.published_at,
              assets: latestApp.assets.map((a) => ({
                name: a.name,
                size: a.size,
                proxyUrl: `${url.origin}/_router/download/${latestApp.tag_name}/${a.name}`,
              })),
            }
          : null,
      },
      { headers: { "Cache-Control": "public, max-age=120" } },
    );
  }

  const dlMatch = /^\/_router\/download\/([^/]+)\/([^/]+)$/.exec(url.pathname);
  if (dlMatch) {
    const [, tag, asset] = dlMatch;
    const ghUrl = `https://github.com/${repo}/releases/download/${encodeURIComponent(tag)}/${encodeURIComponent(asset)}`;
    const resp = await fetch(ghUrl, {
      method,
      headers: { "User-Agent": "stellasora-cf-router/1.0" },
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
  const aliasMode = (env.ALIAS_MODE ?? "proxy").toLowerCase();
  const passthroughMode = (env.PASSTHROUGH_MODE ?? "redirect").toLowerCase();

  if (url.pathname === "/health" || url.pathname === "/_router/status") {
    const routesInfo = await loadRoutesDocument(env, "and");
    const doc = routesInfo.doc;
    return Response.json(
      {
        status: "ok",
        service: "stellasora-cn-uncensor-router",
        r2Bound: Boolean(env.PATCH_BUCKET),
        routesSource: routesInfo.source,
        aliasMode,
        passthroughMode,
        cn: doc?.cn ?? null,
        foreign: doc?.foreign ?? null,
        summary: doc?.summary ?? null,
      },
      { headers: { "Cache-Control": "no-store" } },
    );
  }

  if (url.pathname.startsWith("/_router/")) {
    return handleReleaseHelper(url, env, request.method);
  }

  // 1. `/meta/{and,win,ios}.html` -> decrypt, rewrite manifest & asset checksums, re-encrypt
  const metaMatch = /^\/meta\/(and|win|ios)\.html$/.exec(url.pathname);
  if (metaMatch) {
    const platform = metaMatch[1];
    const [snapshot, routesInfo] = await Promise.all([
      loadSnapshot(env, platform),
      loadRoutesDocument(env, platform),
    ]);
    const routes = routesInfo.doc && routesInfo.doc.platform === platform ? routesInfo.doc.routes : {};
    const updatedEntries = buildUpdatedIndexEntries(routes, snapshot, Boolean(env.PATCH_BUCKET));
    const encoded = await encodeCdnIndex(updatedEntries, CN_INDEX_KEY);
    return new Response(request.method === "HEAD" ? null : encoded, {
      status: 200,
      headers: {
        "Content-Type": "application/octet-stream",
        "Content-Length": String(encoded.byteLength),
        "Cache-Control": "no-store",
        "X-Router-Action": "meta-rewritten",
      },
    });
  }

  // 2. `/res/{plat}/...`, `/{plat}/...`, or `/<ver>/<hash>/<file>`
  const target = extractRequestTarget(url.pathname);
  if (!target) {
    return new Response("Not Found", { status: 404 });
  }

  const { platform, filename } = target;
  const [snapshot, routesInfo] = await Promise.all([
    loadSnapshot(env, platform),
    loadRoutesDocument(env, platform),
  ]);
  const routes = routesInfo.doc && routesInfo.doc.platform === platform ? routesInfo.doc.routes : {};
  const hasLocalStorage = Boolean(env.PATCH_BUCKET);

  // 2a. Manifests (`ss_{plat}.mani`, `ss_{plat}_add.mani`, `p_k_m.ss_{plat}.mani`)
  if (
    filename === snapshot.mainManifestName ||
    filename === snapshot.addManifestName ||
    isPatchManifest(filename, snapshot.mainManifestName)
  ) {
    if (!snapshot.manifests.has(filename)) {
      const cnUrl = buildChinaUrl(cnBase, platform, filename, snapshot, url.search);
      return forwardUpstream(request, cnUrl, "proxy", "cn-manifest-fallback");
    }
    const rewritten = renderManifestText(filename, routes, snapshot, hasLocalStorage);
    const bytes = new TextEncoder().encode(rewritten);
    return new Response(request.method === "HEAD" ? null : bytes, {
      status: 200,
      headers: {
        "Content-Type": "text/plain; charset=utf-8",
        "Content-Length": String(bytes.byteLength),
        "Cache-Control": "no-store",
        "X-Router-Action": "manifest-rewritten",
      },
    });
  }

  // 2b. Routed asset (also map `p_k_n.<name>` new-file patches to `<name>`)
  const routeKey = matchPatchNewAsset(filename) ?? filename;
  const route = routes[routeKey];
  const cnUrl = buildChinaUrl(cnBase, platform, filename, snapshot, url.search);

  if (route && isRouteUsable(routeKey, route, snapshot, hasLocalStorage)) {
    if (route.action === "local") {
      const r2Resp = await serveFromR2(request, env, platform, route);
      if (r2Resp) return r2Resp;
      return forwardUpstream(request, cnUrl, passthroughMode, "cn-r2-miss-fallback");
    }
    if (route.action === "alias") {
      const targetUrl = route.target.url ?? route.proxyTarget;
      const fullTarget = url.search ? `${targetUrl}${url.search}` : targetUrl;
      if (aliasMode === "redirect") {
        return forwardUpstream(request, fullTarget, "redirect", "intl-alias");
      }
      const resp = await forwardUpstream(request, fullTarget, "proxy", "intl-alias");
      if (resp.status !== 404) return resp;
      return forwardUpstream(request, cnUrl, passthroughMode, "cn-404-fallback");
    }
  }

  // 2c. Non-routed asset -> CN official CDN
  return forwardUpstream(request, cnUrl, passthroughMode, "cn-passthrough");
}

export function resetCachesForTest(): void {
  snapshotCache.clear();
  routesCache = null;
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
