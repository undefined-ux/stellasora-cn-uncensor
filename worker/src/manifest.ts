/**
 * Manifest parsing & rewriting logic for Stella Sora (`ss_and.mani`, `ss_and_add.mani`, `p_k_m.*`).
 * Mirrors `AndroidResourceRouter.kt` so game client MD5 / size / CRC / patch-info checks pass 100%.
 */

import type { IndexedResource } from "./cdn-index.ts";
import { md5Hex } from "./md5.ts";

export interface ProxyRouteTarget {
  localPath?: string;
  url?: string;
  md5: string;
  sha256?: string;
  size: number;
  crc: string;
}

export interface ProxyRouteItem {
  action: "alias" | "local" | "delta";
  strategy?: string;
  family?: string;
  layer?: string;
  requestPath?: string;
  cnRequestPath?: string;
  proxyTarget: string;
  official: {
    md5: string;
    size: number;
    crc: string;
  };
  target: ProxyRouteTarget;
}

export interface ProxyRoutesDocument {
  schema: number;
  mode: string;
  platform: string;
  cn: {
    gameVersion: string;
    baseResVer: string;
    latestResVer: string;
    patchCount: number;
  };
  foreign: {
    region: string;
    gameVersion: string;
    baseResVer: string;
    latestResVer: string;
    patchCount: number;
  };
  summary: {
    totalRoutes: number;
    aliasCount: number;
    deltaCount?: number;
    localOverlayCount: number;
  };
  routes: Record<string, ProxyRouteItem>;
}

export interface SnapshotState {
  platform: string;
  mainManifestName: string;
  addManifestName: string;
  chinaIndex: Map<string, IndexedResource>;
  manifests: Map<string, string>;
  latestChinaMd5: Map<string, string>;
  patchVer: number;
  createdAt: number;
}

const PATCH_ASSET_RE = /^p_(\d+)_([undUND])\.(.+)$/;
const PATCH_NEW_ASSET_RE = /^p_(\d+)_[nN]\.(.+)$/;

export function matchPatchNewAsset(filename: string): string | null {
  const m = PATCH_NEW_ASSET_RE.exec(filename);
  return m ? m[2] : null;
}

export function isPatchManifest(filename: string, mainManifestName: string): boolean {
  const escaped = mainManifestName.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  return new RegExp(`^p_\\d+_m\\.${escaped}$`).test(filename);
}

export function parsePatchVer(mainManifest: string): number {
  for (const line of mainManifest.split("\n")) {
    if (line.startsWith("$BIN_DIFF_PATCH_VER:")) {
      const val = Number.parseInt(line.slice("$BIN_DIFF_PATCH_VER:".length).trim(), 10);
      return Number.isFinite(val) && val > 0 ? val : 0;
    }
  }
  return 0;
}

export function parseManifestMd5s(manifestText: string): Map<string, string> {
  const result = new Map<string, string>();
  for (const rawLine of manifestText.split("\n")) {
    const line = rawLine.replace(/\r$/, "");
    if (!line || line.startsWith("$")) continue;
    const firstSep = line.indexOf("|");
    if (firstSep <= 0) continue;
    const secondSep = line.indexOf("|", firstSep + 1);
    if (secondSep <= firstSep + 1) continue;
    result.set(line.slice(0, firstSep), line.slice(firstSep + 1, secondSep).toLowerCase());
  }
  return result;
}

export function isRouteUsable(
  filename: string,
  route: ProxyRouteItem,
  snapshot: SnapshotState,
  hasLocalStorage: boolean,
): boolean {
  // Worker cannot run on-edge SSPATCH1 delta synthesis reliably for large UnityFS bundles.
  if (route.action === "delta") return false;
  if (route.action === "local" && !hasLocalStorage) return false;
  const liveMd5 = snapshot.latestChinaMd5.get(filename);
  if (liveMd5 && liveMd5.toLowerCase() !== route.official.md5.toLowerCase()) {
    return false;
  }
  return true;
}

function rewriteAssetLine(
  line: string,
  routes: Record<string, ProxyRouteItem>,
  snapshot: SnapshotState,
  hasLocalStorage: boolean,
): string {
  const trimmed = line.replace(/\r$/, "");
  if (!trimmed || trimmed.startsWith("$")) return line;
  const sep = trimmed.indexOf("|");
  if (sep <= 0) return line;
  const name = trimmed.slice(0, sep);
  const route = routes[name];
  if (!route || !isRouteUsable(name, route, snapshot, hasLocalStorage)) return line;
  const fields = trimmed.split("|");
  if (fields.length < 5) return line;
  fields[1] = route.target.md5;
  fields[2] = String(route.target.size);
  fields[3] = route.target.crc;
  return line.endsWith("\r") ? `${fields.join("|")}\r` : fields.join("|");
}

export function rewritePatchManifest(
  original: string,
  routes: Record<string, ProxyRouteItem>,
  snapshot: SnapshotState,
  hasLocalStorage: boolean,
): { text: string; patchCount: number; totalPatchBytes: number } {
  const out: string[] = [];
  let patchCount = 0;
  let totalPatchBytes = 0;

  for (const line of original.split("\n")) {
    const trimmed = line.replace(/\r$/, "");
    if (trimmed.startsWith("$BIN_DIFF_PATCH_FILE:")) {
      const spec = trimmed.slice("$BIN_DIFF_PATCH_FILE:".length);
      const parts = spec.split("|");
      const patchName = parts[0] ?? "";
      const m = PATCH_ASSET_RE.exec(patchName);
      const opChar = m ? m[2].toLowerCase() : "";
      const targetName = m ? m[3] : "";
      const route = targetName ? routes[targetName] : undefined;
      const active = Boolean(route && isRouteUsable(targetName, route, snapshot, hasLocalStorage));

      if (active && route) {
        if (opChar === "u") {
          // Strip CN binary-diff directive so client downloads complete uncensored bundle directly
          continue;
        }
        if (opChar === "n") {
          if (parts.length >= 3) {
            parts[1] = route.target.md5;
            parts[2] = String(route.target.size);
          }
          const rewritten = `$BIN_DIFF_PATCH_FILE:${parts.join("|")}`;
          out.push(line.endsWith("\r") ? `${rewritten}\r` : rewritten);
          patchCount++;
          totalPatchBytes += route.target.size;
          continue;
        }
      }

      out.push(line);
      patchCount++;
      const parsedSize = Number.parseInt(parts[2] ?? "0", 10);
      if (Number.isFinite(parsedSize) && parsedSize > 0) {
        totalPatchBytes += parsedSize;
      }
      continue;
    }

    out.push(rewriteAssetLine(line, routes, snapshot, hasLocalStorage));
  }

  return { text: out.join("\n"), patchCount, totalPatchBytes };
}

export function rewriteMainManifest(
  original: string,
  routes: Record<string, ProxyRouteItem>,
  snapshot: SnapshotState,
  hasLocalStorage: boolean,
): string {
  const patchStats = new Map<number, { patchCount: number; totalPatchBytes: number }>();
  for (let k = 1; k <= snapshot.patchVer; k++) {
    const pName = `p_${k}_m.${snapshot.mainManifestName}`;
    const rawPatch = snapshot.manifests.get(pName);
    if (!rawPatch) continue;
    const rewritten = rewritePatchManifest(rawPatch, routes, snapshot, hasLocalStorage);
    patchStats.set(k, {
      patchCount: rewritten.patchCount,
      totalPatchBytes: rewritten.totalPatchBytes,
    });
  }

  const out: string[] = [];
  for (const line of original.split("\n")) {
    const trimmed = line.replace(/\r$/, "");
    if (trimmed.startsWith("$BIN_DIFF_PATCH_INFO:")) {
      const spec = trimmed.slice("$BIN_DIFF_PATCH_INFO:".length);
      const parts = spec.split("|");
      const k = Number.parseInt(parts[0] ?? "", 10);
      const stats = Number.isFinite(k) ? patchStats.get(k) : undefined;
      if (parts.length >= 4 && stats) {
        parts[2] = String(stats.patchCount);
        parts[3] = String(stats.totalPatchBytes);
        const rewritten = `$BIN_DIFF_PATCH_INFO:${parts.join("|")}`;
        out.push(line.endsWith("\r") ? `${rewritten}\r` : rewritten);
        continue;
      }
      out.push(line);
      continue;
    }
    out.push(rewriteAssetLine(line, routes, snapshot, hasLocalStorage));
  }

  return out.join("\n");
}

export function renderManifestText(
  filename: string,
  routes: Record<string, ProxyRouteItem>,
  snapshot: SnapshotState,
  hasLocalStorage: boolean,
): string {
  const original = snapshot.manifests.get(filename);
  if (original === undefined) {
    throw new Error(`Manifest ${filename} not loaded in snapshot`);
  }
  if (filename === snapshot.mainManifestName) {
    return rewriteMainManifest(original, routes, snapshot, hasLocalStorage);
  }
  if (isPatchManifest(filename, snapshot.mainManifestName)) {
    return rewritePatchManifest(original, routes, snapshot, hasLocalStorage).text;
  }
  return original
    .split("\n")
    .map((line) => rewriteAssetLine(line, routes, snapshot, hasLocalStorage))
    .join("\n");
}

export function buildUpdatedIndexEntries(
  routes: Record<string, ProxyRouteItem>,
  snapshot: SnapshotState,
  hasLocalStorage: boolean,
): Map<string, IndexedResource> {
  const updated = new Map<string, IndexedResource>(snapshot.chinaIndex);

  // 1. Update checksums of main, additional, and patch manifests
  const manifestNames = [snapshot.mainManifestName, snapshot.addManifestName];
  for (let k = 1; k <= snapshot.patchVer; k++) {
    const pName = `p_${k}_m.${snapshot.mainManifestName}`;
    if (snapshot.manifests.has(pName)) {
      manifestNames.push(pName);
    }
  }
  for (const mName of manifestNames) {
    const orig = updated.get(mName);
    if (!orig || !snapshot.manifests.has(mName)) continue;
    const rewritten = renderManifestText(mName, routes, snapshot, hasLocalStorage);
    updated.set(mName, { ...orig, checksum: md5Hex(rewritten) });
  }

  // 2. Update checksums of all active routed assets and `p_k_n.<name>` entries
  const activeByName = new Map<string, ProxyRouteItem>();
  for (const [name, route] of Object.entries(routes)) {
    if (isRouteUsable(name, route, snapshot, hasLocalStorage)) {
      activeByName.set(name, route);
    }
  }

  for (const [name, route] of activeByName) {
    const entry = updated.get(name);
    if (entry) {
      updated.set(name, { ...entry, checksum: route.target.md5 });
    }
  }

  const extras = new Map<string, IndexedResource>();
  for (const [idxName, entry] of updated) {
    const targetName = matchPatchNewAsset(idxName);
    if (!targetName) continue;
    const route = activeByName.get(targetName);
    if (!route) continue;
    extras.set(idxName, { ...entry, checksum: route.target.md5 });
    if (!updated.has(targetName)) {
      extras.set(targetName, { ...entry, filename: targetName, checksum: route.target.md5 });
    }
  }
  for (const [k, v] of extras) {
    updated.set(k, v);
  }

  return updated;
}
