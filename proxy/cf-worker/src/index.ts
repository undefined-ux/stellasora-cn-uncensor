/**
 * Ultra-lightweight Zero-CPU Cloudflare Worker Router with Multi-Layer Circuit Breaker.
 *
 * Cost-protection & anti-spike layers:
 *   1. Native Cloudflare Edge Rate Limiters (`IP_RATE_LIMITER`, `GLOBAL_CIRCUIT_BREAKER`,
 *      `DOWNLOAD_RATE_LIMITER`) with built-in `mitigation_timeout` cooldowns (free, 0 extra billing).
 *   2. In-isolate origin concurrency cap (`MAX_CONCURRENT_ORIGIN_FETCHES`) to stop thundering herds.
 *   3. In-isolate sliding-window origin byte budget (`WINDOW_MAX_ORIGIN_BYTES` / 60s) with
 *      automatic cooldown (`CIRCUIT_COOLDOWN_SECONDS`).
 *   4. Manual kill switch (`EMERGENCY_BYPASS=true`) + configurable fuse action (`503` or `cn-fallback`).
 *   5. Pre-rendered full patches (no diff, no AES/Protobuf/MD5 in Worker) + `[limits] cpu_ms = 10`.
 */

export interface RateLimitBinding {
  limit(options: { key: string }): Promise<{ success: boolean }>;
}

export interface Env {
  PATCH_BUCKET?: R2Bucket;
  IP_RATE_LIMITER?: RateLimitBinding;
  GLOBAL_CIRCUIT_BREAKER?: RateLimitBinding;
  DOWNLOAD_RATE_LIMITER?: RateLimitBinding;
  ASSETS_BASE_URL?: string;
  CN_CDN_BASE?: string;
  R2_PREFIX?: string;
  PASSTHROUGH_MODE?: string;
  CACHE_TTL_SECONDS?: string;
  GITHUB_REPO?: string;
  // Circuit breaker & traffic guard configuration
  EMERGENCY_BYPASS?: string;
  CIRCUIT_BREAKER_ACTION?: string; // "503" (default) | "cn-fallback"
  CIRCUIT_COOLDOWN_SECONDS?: string; // default 300
  WINDOW_MAX_ORIGIN_BYTES?: string; // default 536870912 (512 MiB / 60s per isolate)
  MAX_CONCURRENT_ORIGIN_FETCHES?: string; // default 12
  DISABLE_RELEASE_PROXY?: string; // "true" to disable /_router/download/*
}

export interface WorkerFileRef {
  r2Key: string;
  flatName?: string;
  md5: string;
  size: number;
}

export interface WorkerRouteEntry {
  r2Key: string;
  flatName?: string;
  md5: string;
  size: number;
}

export interface FolderIndexMeta {
  shards: number;
  hash: string;
  rev?: string;
  totalEntries: number;
  r2Prefix?: string;
  flatPrefix?: string;
}

export interface FolderShardDoc {
  folders: string[];
  files: Record<string, number>;
}

export interface WorkerManifest {
  schema: number;
  mode: string;
  platform: string;
  built_at_utc: string;
  metaMd5?: string;
  metaFile?: WorkerFileRef;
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
    folderIndexShards?: number;
    folderIndexEntries?: number;
  };
  folderIndex?: FolderIndexMeta;
  manifests: string[];
  manifestHashes?: Record<string, string>;
  manifestFiles?: Record<string, WorkerFileRef>;
  routes: Record<string, WorkerRouteEntry>;
}

const DEFAULT_CN_BASE = "https://nova-static.yostar.cn";
const DEFAULT_GITHUB_REPO = "undefined-ux/stellasora-cn-uncensor";
const V2_MANIFEST_FILENAME = "worker-manifest-v2.json";
const LEGACY_MANIFEST_FILENAME = "worker-manifest.json";
const SUPPORTED_PLATFORMS = new Set(["and", "win", "ios"]);
const FOLDER_HASH_RE = /^[0-9a-f]{32}$/;
const PATCH_NEW_ASSET_RE = /^p_(\d+)_[nN]\.(.+)$/;
const BYTE_WINDOW_MS = 60_000;
const STALE_RETRY_TTL_MS = 5_000;
const DEFAULT_COOLDOWN_SECONDS = 180;
const DEFAULT_WINDOW_MAX_ORIGIN_BYTES = 4 * 1024 * 1024 * 1024; // 4 GiB / 60s per isolate
const DEFAULT_MAX_CONCURRENT_ORIGIN = 64;

interface CachedManifest {
  doc: WorkerManifest | null;
  manifestSet: Set<string>;
  source: string;
  loadedAt: number;
  expiresAt: number;
}

interface CachedFolderShard {
  doc: FolderShardDoc;
  loadedAt: number;
}

interface IsolateFuseState {
  windowStartMs: number;
  windowOriginBytes: number;
  trippedUntilMs: number;
  tripReason: string | null;
  inFlightOrigin: number;
}

const utf8Encoder = new TextEncoder();
const manifestCache = new Map<string, CachedManifest>();
const folderShardCache = new Map<string, CachedFolderShard>();
const manifestVersionByPlatform = new Map<string, string>();
const fuseState: IsolateFuseState = {
  windowStartMs: 0,
  windowOriginBytes: 0,
  trippedUntilMs: 0,
  tripReason: null,
  inFlightOrigin: 0,
};

export function folderIndexShard(filename: string, shardCount: number): number {
  const bytes = utf8Encoder.encode(filename);
  let h = 0x811c9dc5;
  for (let i = 0; i < bytes.length; i++) {
    h ^= bytes[i];
    h = Math.imul(h, 0x01000193);
  }
  return (h >>> 0) % shardCount;
}

function withCacheVersion(url: string, version: string | undefined): string {
  if (!version) return url;
  const sep = url.includes("?") ? "&" : "?";
  return `${url}${sep}v=${encodeURIComponent(version)}`;
}

function pruneStaleFolderShards(platform: string, versionTag: string): void {
  const prev = manifestVersionByPlatform.get(platform);
  if (prev && prev !== versionTag) {
    const stalePrefix = `${platform}:${prev}:`;
    for (const key of folderShardCache.keys()) {
      if (key.startsWith(stalePrefix)) {
        folderShardCache.delete(key);
      }
    }
  }
  if (versionTag) {
    manifestVersionByPlatform.set(platform, versionTag);
  }
}

function normalizeBase(url: string | undefined, fallback: string): string {
  return (url && url.trim() ? url.trim() : fallback).replace(/\/+$/, "");
}

function parsePositiveInt(val: string | undefined, fallback: number): number {
  const n = Number.parseInt(val ?? "", 10);
  return Number.isFinite(n) && n > 0 ? n : fallback;
}

function getCacheTtlMs(env: Env): number {
  return parsePositiveInt(env.CACHE_TTL_SECONDS, 120) * 1000;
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

function getClientIp(request: Request): string {
  return (
    request.headers.get("CF-Connecting-IP") ||
    request.headers.get("X-Forwarded-For")?.split(",")[0]?.trim() ||
    "unknown"
  );
}

function checkIsolateByteFuse(env: Env, now: number): string | null {
  if (fuseState.trippedUntilMs > now) {
    return fuseState.tripReason || "isolate-byte-budget";
  }
  if (fuseState.trippedUntilMs > 0 && fuseState.trippedUntilMs <= now) {
    fuseState.trippedUntilMs = 0;
    fuseState.tripReason = null;
  }
  if (now - fuseState.windowStartMs >= BYTE_WINDOW_MS) {
    fuseState.windowStartMs = now;
    fuseState.windowOriginBytes = 0;
  }
  return null;
}

function recordOriginBytes(env: Env, bytes: number): void {
  if (!Number.isFinite(bytes) || bytes <= 0) return;
  const now = Date.now();
  if (now - fuseState.windowStartMs >= BYTE_WINDOW_MS) {
    fuseState.windowStartMs = now;
    fuseState.windowOriginBytes = 0;
  }
  fuseState.windowOriginBytes += bytes;
  const maxBytes = parsePositiveInt(env.WINDOW_MAX_ORIGIN_BYTES, DEFAULT_WINDOW_MAX_ORIGIN_BYTES);
  if (fuseState.windowOriginBytes >= maxBytes) {
    const cooldownMs = parsePositiveInt(env.CIRCUIT_COOLDOWN_SECONDS, DEFAULT_COOLDOWN_SECONDS) * 1000;
    fuseState.trippedUntilMs = now + cooldownMs;
    fuseState.tripReason = `byte-budget-exceeded:${fuseState.windowOriginBytes}`;
  }
}

function buildCircuitOpenResponse(
  reason: string,
  env: Env,
  fallbackCnUrl: string | null,
  statusCode: number = 503,
): Response {
  const action = (env.CIRCUIT_BREAKER_ACTION ?? "503").toLowerCase();
  const retryAfter = String(parsePositiveInt(env.CIRCUIT_COOLDOWN_SECONDS, DEFAULT_COOLDOWN_SECONDS));

  if (statusCode !== 429 && action === "cn-fallback" && fallbackCnUrl) {
    return new Response(null, {
      status: 302,
      headers: {
        Location: fallbackCnUrl,
        "Cache-Control": "no-store",
        "X-Circuit-Breaker": `cn-fallback:${reason}`,
      },
    });
  }

  return Response.json(
    {
      error: statusCode === 429 ? "rate_limited" : "circuit_breaker_open",
      reason,
      retryAfterSeconds: Number.parseInt(retryAfter, 10),
    },
    {
      status: statusCode,
      headers: {
        "Retry-After": retryAfter,
        "Cache-Control": "no-store",
        "X-Circuit-Breaker": reason,
      },
    },
  );
}

async function checkCircuitBreaker(
  request: Request,
  env: Env,
  kind: "game" | "download",
  fallbackCnUrl: string | null,
): Promise<Response | null> {
  // 1. Manual emergency kill switch
  if ((env.EMERGENCY_BYPASS ?? "").toLowerCase() === "true") {
    return buildCircuitOpenResponse("emergency-bypass", env, fallbackCnUrl, 503);
  }

  // 2. Isolate-level byte-budget fuse
  const now = Date.now();
  const isolateReason = checkIsolateByteFuse(env, now);
  if (isolateReason) {
    return buildCircuitOpenResponse(isolateReason, env, fallbackCnUrl, 503);
  }

  // 3. Cloudflare Native Edge Global Burst Circuit Breaker (free binding)
  if (env.GLOBAL_CIRCUIT_BREAKER) {
    const globalRes = await env.GLOBAL_CIRCUIT_BREAKER.limit({ key: "global" });
    if (!globalRes.success) {
      const cooldownMs = parsePositiveInt(env.CIRCUIT_COOLDOWN_SECONDS, DEFAULT_COOLDOWN_SECONDS) * 1000;
      fuseState.trippedUntilMs = now + cooldownMs;
      fuseState.tripReason = "global-burst-limit";
      return buildCircuitOpenResponse("global-burst-limit", env, fallbackCnUrl, 503);
    }
  }

  // 4. Cloudflare Native Edge Per-IP Rate Limiter (free binding)
  const ip = getClientIp(request);
  if (kind === "download" && env.DOWNLOAD_RATE_LIMITER) {
    const dlRes = await env.DOWNLOAD_RATE_LIMITER.limit({ key: `dl:${ip}` });
    if (!dlRes.success) {
      return buildCircuitOpenResponse("download-ip-rate-limit", env, null, 429);
    }
  } else if (env.IP_RATE_LIMITER) {
    const ipRes = await env.IP_RATE_LIMITER.limit({ key: `ip:${ip}` });
    if (!ipRes.success) {
      return buildCircuitOpenResponse("ip-rate-limit", env, null, 429);
    }
  }

  return null;
}

async function tryFetchR2Manifest(
  env: Env,
  platform: string,
  filename: string,
): Promise<{ doc: WorkerManifest; source: string } | null> {
  if (!env.PATCH_BUCKET) return null;
  const key = `${getPlatformPrefix(env, platform)}/${filename}`;
  try {
    const obj = await env.PATCH_BUCKET.get(key);
    if (obj) {
      const doc = (await obj.json()) as WorkerManifest;
      return { doc, source: `r2://${key}` };
    }
  } catch {
    // Fall back to GitHub Release origin if R2 read/parse fails
  }
  return null;
}

async function tryFetchOriginManifest(
  assetsBase: string | null,
  filename: string,
): Promise<{ doc: WorkerManifest; source: string } | null> {
  if (!assetsBase) return null;
  const manifestUrl = `${assetsBase}/${filename}`;
  try {
    const resp = await fetch(manifestUrl, {
      headers: { "User-Agent": "stellasora-cf-router/2.2" },
      redirect: "follow",
      cf: {
        cacheEverything: true,
        cacheTtlByStatus: { "200-299": 60, "400-599": 0 },
      },
    } as RequestInit);
    if (resp.ok) {
      const doc = (await resp.json()) as WorkerManifest;
      return { doc, source: manifestUrl };
    }
  } catch {
    // Fall through cleanly
  }
  return null;
}

async function loadWorkerManifest(env: Env, platform: string): Promise<CachedManifest> {
  const now = Date.now();
  const ttlMs = getCacheTtlMs(env);
  const cached = manifestCache.get(platform);
  if (cached && cached.doc !== null && now < cached.expiresAt) {
    return cached;
  }

  const assetsBase = getAssetsBaseUrl(env, platform);
  const hasCachedV2 = Boolean(cached && cached.doc !== null && (cached.doc.schema ?? 1) >= 2);
  let fetched: { doc: WorkerManifest; source: string } | null = null;

  // 1. Prioritize R2 when PATCH_BUCKET is bound (prefer schema v2; fall back to R2 legacy v1 unless holding cached v2)
  if (env.PATCH_BUCKET) {
    fetched = await tryFetchR2Manifest(env, platform, V2_MANIFEST_FILENAME);
    if (!fetched && !hasCachedV2) {
      fetched = await tryFetchR2Manifest(env, platform, LEGACY_MANIFEST_FILENAME);
    }
  }

  // 2. Fall back to remote origin (GitHub Release), preferring dedicated schema v2 manifest
  if (!fetched) {
    fetched = await tryFetchOriginManifest(assetsBase, V2_MANIFEST_FILENAME);
  }

  // 3. If v2 manifest is transiently unavailable (e.g. during GitHub --clobber cutover) and we already
  //    hold a known-good v2 manifest, keep serving it (stale-while-error) instead of downgrading to v1.
  if (!fetched && hasCachedV2 && cached) {
    const retained: CachedManifest = {
      ...cached,
      expiresAt: now + Math.min(ttlMs, STALE_RETRY_TTL_MS),
    };
    manifestCache.set(platform, retained);
    return retained;
  }

  // 4. Fall back to remote legacy v1 `worker-manifest.json` when v2 has not been published yet
  if (!fetched) {
    fetched = await tryFetchOriginManifest(assetsBase, LEGACY_MANIFEST_FILENAME);
  }

  if (fetched) {
    pruneStaleFolderShards(platform, fetched.doc.folderIndex?.rev || fetched.doc.built_at_utc || "");
    const entry: CachedManifest = {
      doc: fetched.doc,
      manifestSet: new Set(fetched.doc.manifests ?? []),
      source: fetched.source,
      loadedAt: now,
      expiresAt: now + ttlMs,
    };
    manifestCache.set(platform, entry);
    return entry;
  }

  // 5. Preserve last known-good manifest on transient refresh failure with short retry backoff
  if (cached && cached.doc !== null) {
    const retained: CachedManifest = {
      ...cached,
      expiresAt: now + Math.min(ttlMs, STALE_RETRY_TTL_MS),
    };
    manifestCache.set(platform, retained);
    return retained;
  }

  // 6. Cold-start miss: do not poison the cache so the next request retries immediately once origin recovers
  return {
    doc: null,
    manifestSet: new Set(),
    source: assetsBase ? `pending:${assetsBase}` : "none",
    loadedAt: now,
    expiresAt: 0,
  };
}

async function resolveCnFolder(
  env: Env,
  platform: string,
  manifest: WorkerManifest | null,
  filename: string,
): Promise<string | null> {
  const fi = manifest?.folderIndex;
  if (!fi || !Number.isFinite(fi.shards) || fi.shards <= 0) {
    return null;
  }
  const shardId = folderIndexShard(filename, fi.shards);
  const shardHex = shardId.toString(16).padStart(2, "0");
  const versionTag = fi.rev || manifest?.built_at_utc || "";
  const cacheKey = `${platform}:${versionTag}:${shardHex}`;
  const now = Date.now();

  const cached = folderShardCache.get(cacheKey);
  if (cached) {
    const idx = cached.doc.files?.[filename];
    return idx !== undefined ? cached.doc.folders?.[idx] ?? null : null;
  }

  const flatPrefix = fi.flatPrefix || "cn-folders-";
  const shardFile = `${flatPrefix}${shardHex}.json`;
  let shardDoc: FolderShardDoc | null = null;

  if (env.PATCH_BUCKET) {
    const r2Subdir = (fi.r2Prefix || "folders").replace(/^\/+|\/+$/g, "");
    const key = `${getPlatformPrefix(env, platform)}/${r2Subdir}/${shardFile}`;
    try {
      const obj = await env.PATCH_BUCKET.get(key);
      if (obj) {
        shardDoc = (await obj.json()) as FolderShardDoc;
      }
    } catch {
      // Fall back to GitHub Release origin if R2 read/parse fails
    }
  }

  if (!shardDoc) {
    const assetsBase = getAssetsBaseUrl(env, platform);
    if (assetsBase) {
      const baseShardUrl = `${assetsBase}/${encodeURIComponent(shardFile)}`;
      const shardUrl = fi.rev ? baseShardUrl : withCacheVersion(baseShardUrl, versionTag);
      const okTtl = fi.rev ? 86400 : versionTag ? 3600 : 60;
      try {
        const resp = await fetch(shardUrl, {
          headers: { "User-Agent": "stellasora-cf-router/2.2" },
          redirect: "follow",
          cf: {
            cacheEverything: true,
            cacheTtlByStatus: { "200-299": okTtl, "400-599": 0 },
          },
        } as RequestInit);
        if (resp.ok) {
          shardDoc = (await resp.json()) as FolderShardDoc;
        }
      } catch {
        // Fall through cleanly
      }
    }
  }

  if (shardDoc) {
    folderShardCache.set(cacheKey, { doc: shardDoc, loadedAt: now });
  }
  const idx = shardDoc?.files?.[filename];
  return idx !== undefined ? shardDoc?.folders?.[idx] ?? null : null;
}

export interface ParsedResourcePath {
  platform: string;
  filename: string;
  encodedFilename: string;
  cnRelativePath: string;
  hasFolder: boolean;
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
  let rawFilename: string | null = null;
  let folderPrefix = "";
  let hasFolder = false;
  if (rest.length === 1) {
    rawFilename = rest[0];
  } else if (rest.length === 3 && /^\d+$/.test(rest[0]) && FOLDER_HASH_RE.test(rest[1])) {
    folderPrefix = `${rest[0]}/${rest[1]}/`;
    rawFilename = rest[2];
    hasFolder = true;
  }

  if (!rawFilename) return null;
  let filename: string;
  try {
    filename = decodeURIComponent(rawFilename);
  } catch {
    return null;
  }
  if (
    !filename ||
    filename === "." ||
    filename === ".." ||
    filename.includes("/") ||
    filename.includes("\\")
  ) {
    return null;
  }
  const encodedFilename = encodeURIComponent(filename);
  return {
    platform,
    filename,
    encodedFilename,
    cnRelativePath: `/res/${platform}/${folderPrefix}${encodedFilename}`,
    hasFolder,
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
  env: Env,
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

  try {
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
      recordOriginBytes(env, parsed.length);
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
    recordOriginBytes(env, obj.size);
    return new Response(obj.body, {
      status: 200,
      headers: { ...baseHeaders, "Content-Length": String(obj.size) },
    });
  } catch {
    return null;
  }
}

async function serveRemoteAsset(
  request: Request,
  env: Env,
  assetUrl: string,
  contentType: string,
  cacheControl: string,
  edgeCacheTtl: number,
  actionHeader: string,
  fallbackCnUrl: string | null,
  etag?: string,
): Promise<Response | null> {
  const maxConcurrent = parsePositiveInt(env.MAX_CONCURRENT_ORIGIN_FETCHES, DEFAULT_MAX_CONCURRENT_ORIGIN);
  if (fuseState.inFlightOrigin >= maxConcurrent) {
    return buildCircuitOpenResponse("origin-concurrency-limit", env, fallbackCnUrl, 503);
  }

  fuseState.inFlightOrigin++;
  try {
    const reqHeaders = new Headers({ "User-Agent": "stellasora-cf-router/2.2" });
    const rangeHeader = request.headers.get("Range");
    if (rangeHeader) {
      reqHeaders.set("Range", rangeHeader);
    }
    const upstream = await fetch(assetUrl, {
      method: request.method,
      headers: reqHeaders,
      redirect: "follow",
      cf: rangeHeader
        ? undefined
        : {
            cacheEverything: true,
            cacheTtlByStatus: { "200-299": edgeCacheTtl, "400-599": 0 },
          },
    } as RequestInit);

    if (!upstream.ok && upstream.status !== 206) {
      return null;
    }

    const contentLength = Number.parseInt(upstream.headers.get("Content-Length") ?? "0", 10);
    if (request.method !== "HEAD" && Number.isFinite(contentLength) && contentLength > 0) {
      recordOriginBytes(env, contentLength);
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
  } finally {
    fuseState.inFlightOrigin = Math.max(0, fuseState.inFlightOrigin - 1);
  }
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

  const headers = new Headers({ "User-Agent": "stellasora-cf-router/2.2" });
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

async function handleReleaseHelper(request: Request, url: URL, env: Env): Promise<Response> {
  const blocked = await checkCircuitBreaker(request, env, "download", null);
  if (blocked) return blocked;

  const repo = env.GITHUB_REPO?.trim() || DEFAULT_GITHUB_REPO;

  if (url.pathname === "/_router/releases/latest") {
    const apiResp = await fetch(`https://api.github.com/repos/${repo}/releases?per_page=20`, {
      headers: {
        "User-Agent": "stellasora-cf-router/2.2",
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
    if ((env.DISABLE_RELEASE_PROXY ?? "").toLowerCase() === "true") {
      return Response.json({ error: "release_proxy_disabled" }, { status: 403 });
    }
    const [, tag, asset] = dlMatch;
    const ghUrl = `https://github.com/${repo}/releases/download/${encodeURIComponent(tag)}/${encodeURIComponent(asset)}`;
    const resp = await fetch(ghUrl, {
      method: request.method,
      headers: { "User-Agent": "stellasora-cf-router/2.2" },
      redirect: "follow",
    });
    const contentLength = Number.parseInt(resp.headers.get("Content-Length") ?? "0", 10);
    if (request.method !== "HEAD" && Number.isFinite(contentLength) && contentLength > 0) {
      recordOriginBytes(env, contentLength);
    }
    const outHeaders = new Headers(resp.headers);
    outHeaders.set("X-Router-Action", "github-release-proxy");
    return new Response(request.method === "HEAD" ? null : resp.body, {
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

  // 1. Health & diagnostic status (never blocked by fuse so monitoring always works)
  if (url.pathname === "/" || url.pathname === "/health" || url.pathname === "/_router/status") {
    const loaded = await loadWorkerManifest(env, "and");
    const now = Date.now();
    const isolateFuseActive = fuseState.trippedUntilMs > now;
    return Response.json(
      {
        status: "ok",
        service: "stellasora-cn-uncensor-router",
        mode: "prerendered-full",
        ready: Boolean(loaded.doc),
        r2Bound: Boolean(env.PATCH_BUCKET),
        assetsSource: loaded.source,
        passthroughMode,
        circuitBreaker: {
          emergencyBypass: (env.EMERGENCY_BYPASS ?? "").toLowerCase() === "true",
          action: (env.CIRCUIT_BREAKER_ACTION ?? "503").toLowerCase(),
          nativeLimitersBound: {
            ip: Boolean(env.IP_RATE_LIMITER),
            global: Boolean(env.GLOBAL_CIRCUIT_BREAKER),
            download: Boolean(env.DOWNLOAD_RATE_LIMITER),
          },
          isolateFuseTripped: isolateFuseActive,
          isolateTripReason: isolateFuseActive ? fuseState.tripReason : null,
          windowOriginBytes: fuseState.windowOriginBytes,
          windowMaxOriginBytes: parsePositiveInt(env.WINDOW_MAX_ORIGIN_BYTES, DEFAULT_WINDOW_MAX_ORIGIN_BYTES),
          inFlightOrigin: fuseState.inFlightOrigin,
          maxConcurrentOrigin: parsePositiveInt(env.MAX_CONCURRENT_ORIGIN_FETCHES, DEFAULT_MAX_CONCURRENT_ORIGIN),
        },
        builtAtUtc: loaded.doc?.built_at_utc ?? null,
        cn: loaded.doc?.cn ?? null,
        foreign: loaded.doc?.foreign ?? null,
        summary: loaded.doc?.summary ?? null,
        folderIndex: loaded.doc?.folderIndex ?? null,
      },
      { headers: { "Cache-Control": "no-store" } },
    );
  }

  if (url.pathname.startsWith("/_router/")) {
    return handleReleaseHelper(request, url, env);
  }

  // 2. Pre-rendered `/meta/{and,win,ios}.html` (also tolerate leading double slashes)
  const metaMatch = /^\/+meta\/(and|win|ios)\.html$/.exec(url.pathname);
  if (metaMatch) {
    const platform = metaMatch[1];
    const cnMetaUrl = `${cnBase}/meta/${platform}.html${url.search}`;
    const blocked = await checkCircuitBreaker(request, env, "game", cnMetaUrl);
    if (blocked) return blocked;

    const loadedMeta = await loadWorkerManifest(env, platform);
    const metaRef = loadedMeta.doc?.metaFile;
    const metaEtag = metaRef?.md5 || loadedMeta.doc?.metaMd5;

    if (env.PATCH_BUCKET) {
      const r2Rel = (metaRef?.r2Key ?? `meta/${platform}.html`).replace(/^\/+/, "");
      const key = `${getPlatformPrefix(env, platform)}/${r2Rel}`;
      const r2Resp = await serveR2Object(
        request,
        env,
        env.PATCH_BUCKET,
        key,
        "application/octet-stream",
        "public, max-age=60",
        "r2-prerendered-meta",
        metaEtag,
      );
      if (r2Resp) return r2Resp;
    }
    const assetsBase = getAssetsBaseUrl(env, platform);
    if (assetsBase) {
      const metaFlatName = metaRef?.flatName;
      const metaVersion = metaEtag || loadedMeta.doc?.built_at_utc;
      const metaUrl = metaFlatName
        ? `${assetsBase}/${encodeURIComponent(metaFlatName)}`
        : withCacheVersion(`${assetsBase}/meta--${platform}.html`, metaVersion);
      const ghResp = await serveRemoteAsset(
        request,
        env,
        metaUrl,
        "application/octet-stream",
        "public, max-age=60",
        metaFlatName ? 86400 : metaVersion ? 3600 : 60,
        "origin-prerendered-meta",
        cnMetaUrl,
        metaEtag,
      );
      if (ghResp) return ghResp;
    }
    return passthroughChina(request, cnMetaUrl, passthroughMode, "cn-meta-fallback");
  }

  // 3. `/res/{plat}/...`, `/{plat}/...`, or `/<ver>/<hash>/<file>`
  const parsed = parseResourcePath(url.pathname);
  if (!parsed) {
    return new Response("Not Found", { status: 404 });
  }

  const { platform, filename, encodedFilename, cnRelativePath, hasFolder } = parsed;
  const rawCnUrl = `${cnBase}${cnRelativePath}${url.search}`;
  const blocked = await checkCircuitBreaker(request, env, "game", rawCnUrl);
  if (blocked) return blocked;

  const loaded = await loadWorkerManifest(env, platform);
  const prefix = getPlatformPrefix(env, platform);
  const assetsBase = getAssetsBaseUrl(env, platform);

  // 3a. Pre-rendered manifest (`ss_{plat}.mani`, `ss_{plat}_add.mani`, `p_k_m.*`)
  if (loaded.manifestSet.has(filename)) {
    const manifestRef = loaded.doc?.manifestFiles?.[filename];
    const manifestEtag = manifestRef?.md5 || loaded.doc?.manifestHashes?.[filename];
    const manifestVersion = manifestEtag || loaded.doc?.built_at_utc;
    if (env.PATCH_BUCKET) {
      const r2Rel = (manifestRef?.r2Key ?? `manifests/${filename}`).replace(/^\/+/, "");
      const r2Resp = await serveR2Object(
        request,
        env,
        env.PATCH_BUCKET,
        `${prefix}/${r2Rel}`,
        "text/plain; charset=utf-8",
        "public, max-age=60",
        "r2-prerendered-manifest",
        manifestEtag,
      );
      if (r2Resp) return r2Resp;
    }
    if (assetsBase) {
      const manifestFlatName = manifestRef?.flatName;
      const manifestUrl = manifestFlatName
        ? `${assetsBase}/${encodeURIComponent(manifestFlatName)}`
        : withCacheVersion(`${assetsBase}/manifest--${encodeURIComponent(filename)}`, manifestVersion);
      const ghResp = await serveRemoteAsset(
        request,
        env,
        manifestUrl,
        "text/plain; charset=utf-8",
        "public, max-age=60",
        manifestFlatName ? 86400 : manifestVersion ? 3600 : 60,
        "origin-prerendered-manifest",
        rawCnUrl,
        manifestEtag,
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
        env,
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
      const assetUrl = route.flatName
        ? `${assetsBase}/${encodeURIComponent(route.flatName)}`
        : withCacheVersion(`${assetsBase}/${encodeURIComponent(routeKey)}`, route.md5);
      const ghResp = await serveRemoteAsset(
        request,
        env,
        assetUrl,
        "application/octet-stream",
        "public, max-age=3600",
        route.flatName || route.md5 ? 86400 : 3600,
        "origin-full-patch",
        rawCnUrl,
        route.md5,
      );
      if (ghResp) return ghResp;
    }
  }

  // 3c. Unmodified official asset -> resolve CN folder hash for flat LocalResServerUrl paths, then 302/proxy
  let targetCnUrl = rawCnUrl;
  if (!hasFolder && loaded.doc?.folderIndex) {
    const folder = await resolveCnFolder(env, platform, loaded.doc, filename);
    if (folder) {
      targetCnUrl = `${cnBase}/res/${platform}/${folder}/${encodedFilename}${url.search}`;
    }
  }
  return passthroughChina(request, targetCnUrl, passthroughMode, "cn-passthrough");
}

export function resetCachesForTest(): void {
  manifestCache.clear();
  folderShardCache.clear();
  manifestVersionByPlatform.clear();
  fuseState.windowStartMs = 0;
  fuseState.windowOriginBytes = 0;
  fuseState.trippedUntilMs = 0;
  fuseState.tripReason = null;
  fuseState.inFlightOrigin = 0;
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
