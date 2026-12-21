const PREFIX = "stella-patch/v1/";

// The manifest and bundles share one version pointer. Never cache a mutable
// filename across releases. Only immutable, complete bodies go into Cache API.
export async function serveR2Patch(request, route, bucket, ctx) {
  const unavailable = () => new Response(null, {
    status: 503, headers: { "Cache-Control": "no-store", "Retry-After": "10" },
  });
  if (!bucket) return unavailable();
  try {
    const current = await bucket.get(PREFIX + "current.json");
    if (!current) return unavailable();
    const { version, files } = await current.json();
    const file = files[route.platform + "/" + route.filename];
    if (!file) return new Response(null, { status: 404, headers: { "Cache-Control": "no-store" } });
    const { sha256, size } = file;
    if (!/^[0-9a-f]{64}$/.test(sha256) || !Number.isSafeInteger(size) || size <= 0) {
      return unavailable();
    }

    const etag = '"' + sha256 + '"';
    const headers = new Headers({
      "Content-Type": route.isManifest ? "text/plain; charset=utf-8" : "application/octet-stream",
      "Content-Length": String(size),
      "Accept-Ranges": "bytes",
      "Cache-Control": route.isManifest ? "no-store" : "no-cache, no-transform",
      "X-Patch-Version": version,
      ETag: etag,
    });
    if (request.headers.get("If-None-Match") === etag) {
      headers.delete("Content-Length");
      return new Response(null, { status: 304, headers });
    }
    if (request.method === "HEAD") return new Response(null, { headers });

    const ifRange = request.headers.get("If-Range");
    const range = !ifRange || ifRange === etag ? request.headers.get("Range") : null;
    const part = range ? singleRange(range, size) : null;
    if (part === false) {
      return new Response(null, { status: 416, headers: {
        "Content-Range": "bytes */" + size, "Cache-Control": "no-store",
      } });
    }
    if (part) {
      headers.set("Content-Range", `bytes ${part.offset}-${part.offset + part.length - 1}/${size}`);
      headers.set("Content-Length", String(part.length));
    }

    const cache = !route.isManifest && ctx && globalThis.caches?.default;
    const key = new URL("/_r2_cache/" + sha256, request.url).href;
    const status = part ? 206 : 200;
    if (cache) {
      const lookup = new Request(key, { headers: part ? { Range: range } : {} });
      const hit = await cache.match(lookup).catch(() => null);
      if (hit?.status === status && (!part || hit.headers.get("Content-Range") === headers.get("Content-Range"))) {
        return new Response(hit.body, { status, headers });
      }
      if (hit) await hit.body?.cancel();
    }

    const object = await bucket.get(PREFIX + "blobs/" + sha256, part ? { range: part } : {});
    if (!object || object.size !== size) {
      await object?.body?.cancel();
      return unavailable();
    }
    const response = new Response(object.body, { status, headers });
    if (cache && !part) {
      const copy = response.clone();
      copy.headers.set("Cache-Control", "public, max-age=604800, immutable");
      ctx.waitUntil(cache.put(key, copy).catch(() => console.warn("Patch cache write failed")));
    }
    return response;
  } catch (error) {
    console.error("R2 patch read failed", route.platform, route.filename, error.name);
    return unavailable();
  }
}

// Ignore unsupported units and multipart ranges. Reject unsatisfiable byte ranges.
function singleRange(value, size) {
  const match = /^bytes=(\d*)-(\d*)$/i.exec(value.trim());
  if (!match || (!match[1] && !match[2])) return null;
  const offset = match[1] ? Number(match[1]) : Math.max(0, size - Number(match[2]));
  const end = match[1] && match[2] ? Math.min(size - 1, Number(match[2])) : size - 1;
  return offset > end ? false : { offset, length: end - offset + 1 };
}
