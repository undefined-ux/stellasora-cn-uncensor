import { buildHelperLinks } from "./llm.js";

const PLATFORMS = [
  {
    code: "win",
    dir: "win",
    verKey: "windows",
    name: "Windows",
    badge: "PC",
    helperKey: "windows",
    helperDesc:
      "中国大陆用户推荐使用 stella-helper.exe 下载并安装补丁，可绕过 Cloudflare 高峰时段卡顿与 CNB 429 限速。",
    steps: [
      "打开游戏目录 <code>&lt;游戏安装位置&gt;\\StellaSora_CN\\</code>（默认路径为 <code>C:\\YostarGames\\StellaSora_CN\\client_config.ini</code>）。",
      "默认情况下不存在 <code>client_config.ini</code>，直接新建该文件并写入下方 JSON；若已存在，请将字段合并进去并保留其他无关字段。",
      "保存文件并正常启动游戏，客户端会自动请求 <code>/patch/win/ss_win.mani</code> 增量更新资源。",
    ],
    note: "支持官方启动器与正常 OTA 更新；如需还原，删除 client_config.ini 或移除 PatchResServerUrl 字段即可。",
  },
  {
    code: "and",
    dir: "android",
    verKey: "android",
    name: "Android",
    badge: "APK",
    helperKey: "android",
    helperDesc:
      "中国大陆用户推荐使用 stella-helper-android.apk 下载补丁（写入游戏目录需 Shizuku 或 Root），可绕过 Cloudflare 高峰时段卡顿与 CNB 429 限速。",
    steps: [
      "打开设备目录 <code>/storage/emulated/0/Android/data/com.RoamingStar.StellaSora/files/</code>。",
      "默认情况下不存在 <code>client_config.ini</code>，直接在该目录下新建 <code>client_config.ini</code> 并写入下方 JSON；若已存在则合并字段并保留其他配置。",
      "保存后重启游戏，客户端会自动追加 <code>/and/ss_and.mani</code> 拉取补丁。",
    ],
    note: "请确保设备可直接访问该 HTTPS 域名；本地调试时可使用 adb reverse 转发。",
  },
  {
    code: "ios",
    dir: "ios",
    verKey: "ios",
    name: "iOS",
    badge: "IPA",
    mitm: true,
    steps: [
      "首先清除游戏数据（卸载重装或清理本地资源缓存），确保客户端重新拉取官方清单。",
      "下载下方对应电脑系统的 <code>ios-mitm</code> 安装包并解压，Windows 双击 <code>start.bat</code>，macOS / Linux 运行 <code>./start.sh</code>（监听 <code>8080</code> 端口）。",
      "手机与电脑连接同一局域网，在 iOS Wi-Fi 代理中填入电脑局域网 IP 与端口 <code>8080</code>，访问 <code>http://mitm.it</code> 安装并在「设置 → 通用 → 关于本机 → 证书信任设置」中信任 mitmproxy CA 证书。",
      "启动游戏，等待客户端自动写入 <code>client_config.ini</code> 并完成资源更新后，即可关闭手机代理。",
    ],
    note: "配置写入成功后无需保持代理，后续正常启动游戏即可增量拉取反和谐补丁。",
  },
];

const IOS_MITM_PACKAGES = [
  { label: "Windows (x64)", file: "ios-mitm-windows-x64.zip" },
  { label: "macOS (Apple Silicon)", file: "ios-mitm-macos-arm64.tar.gz" },
  { label: "macOS (Intel)", file: "ios-mitm-macos-x64.tar.gz" },
  { label: "Linux (x64)", file: "ios-mitm-linux-x64.tar.gz" },
];

const COMPLETED_STATES = new Map([
  ["success", ["ok", "构建成功"]],
  ["failure", ["bad", "构建失败"]],
  ["timed_out", ["bad", "构建超时"]],
  ["startup_failure", ["bad", "启动失败"]],
  ["cancelled", ["", "已取消"]],
  ["skipped", ["", "已跳过"]],
]);

const ACTIVE_STATES = new Map([
  ["in_progress", ["busy", "构建中"]],
  ["queued", ["busy", "排队中"]],
  ["waiting", ["busy", "等待中"]],
  ["pending", ["busy", "排队中"]],
  ["requested", ["busy", "已触发"]],
]);

export function detectDefaultPlatform(userAgent) {
  const ua = String(userAgent || "");
  if (/iPhone|iPad|iPod/i.test(ua)) return "ios";
  if (/Android/i.test(ua)) return "and";
  return "win";
}

export function findPlatform(platformKey) {
  const key = String(platformKey || "").toLowerCase();
  return PLATFORMS.find((p) => p.code === key || p.dir === key || p.verKey === key) || null;
}

const PLATFORM_ICONS = {
  win: '<path fill="#fff" d="M0 1.75L5.7 1v5.5H0V1.75zm6.4-.84L14 0v6.5H6.4V.91zM0 7.2h5.7v5.5L0 11.95V7.2zm6.4 0H14v6.5l-7.6-1.08V7.2z"/>',
  and: '<path fill="#fff" d="M10.45 4.42l1.02-1.77a.25.25 0 0 0-.43-.25L9.99 4.2a6.45 6.45 0 0 0-5.98 0L2.96 2.4a.25.25 0 0 0-.43.25l1.02 1.77A5.95 5.95 0 0 0 .5 9.5h13a5.95 5.95 0 0 0-3.05-5.08zM4.25 7.5a.65.65 0 1 1 0-1.3.65.65 0 0 1 0 1.3zm5.5 0a.65.65 0 1 1 0-1.3.65.65 0 0 1 0 1.3z"/>',
  ios: '<path fill="#fff" d="M11.15 7.42c-.02-1.76 1.44-2.61 1.5-2.65-.82-1.2-2.1-1.36-2.55-1.38-1.08-.11-2.12.64-2.67.64-.55 0-1.4-.62-2.3-.6-1.18.02-2.27.69-2.88 1.75-1.23 2.13-.31 5.29.88 7.02.58.85 1.28 1.8 2.2 1.76.88-.04 1.22-.57 2.28-.57 1.07 0 1.37.57 2.3.55.95-.02 1.55-.86 2.13-1.71.67-.98.95-1.93.97-1.98-.02-.01-1.84-.71-1.86-2.83zM9.4 2.25c.49-.59.82-1.41.73-2.25-.7.03-1.56.47-2.06 1.06-.45.52-.85 1.36-.74 2.16.79.06 1.59-.4 2.07-.97z"/>',
};

function estimateTextWidth(text) {
  let width = 0;
  for (const ch of String(text)) {
    if ("ilI.,·|! ".includes(ch)) width += 4;
    else if ("mwMW".includes(ch)) width += 9.5;
    else if (ch >= "A" && ch <= "Z") width += 7.5;
    else width += 6.7;
  }
  return Math.ceil(width);
}

function renderBadgeSvg({ label, message, color, icon }) {
  const iconWidth = icon ? 16 : 0;
  const labelWidth = estimateTextWidth(label) + iconWidth + 14;
  const messageWidth = estimateTextWidth(message) + 14;
  const totalWidth = labelWidth + messageWidth;
  const labelCenterX = iconWidth + (labelWidth - iconWidth) / 2;
  const messageCenterX = labelWidth + messageWidth / 2;
  const safeLabel = escapeHtml(label);
  const safeMessage = escapeHtml(message);
  const safeAria = escapeHtml(`${label}: ${message}`);
  const iconSvg = icon ? `<svg x="6" y="4" width="12" height="12" viewBox="0 0 14 14">${icon}</svg>` : "";

  return `<svg xmlns="http://www.w3.org/2000/svg" width="${totalWidth}" height="20" role="img" aria-label="${safeAria}"><title>${safeAria}</title><linearGradient id="s" x2="0" y2="100%"><stop offset="0" stop-color="#bbb" stop-opacity=".1"/><stop offset="1" stop-opacity=".1"/></linearGradient><clipPath id="r"><rect width="${totalWidth}" height="20" rx="3" fill="#fff"/></clipPath><g clip-path="url(#r)"><rect width="${labelWidth}" height="20" fill="#555"/><rect x="${labelWidth}" width="${messageWidth}" height="20" fill="${color}"/><rect width="${totalWidth}" height="20" fill="url(#s)"/></g>${iconSvg}<g fill="#fff" text-anchor="middle" font-family="Verdana,Geneva,DejaVu Sans,sans-serif" text-rendering="geometricPrecision" font-size="11"><text x="${labelCenterX}" y="15" fill="#010101" fill-opacity=".3">${safeLabel}</text><text x="${labelCenterX}" y="14">${safeLabel}</text><text x="${messageCenterX}" y="15" fill="#010101" fill-opacity=".3">${safeMessage}</text><text x="${messageCenterX}" y="14">${safeMessage}</text></g></svg>`;
}

function formatBadgeMessage(ver, manifest) {
  const parts = [];
  if (ver?.cn) parts.push(`CN ${ver.cn}`);
  if (ver?.intl) parts.push(`INTL ${ver.intl}`);
  if (parts.length > 0) return parts.join(" · ");
  if (manifest?.version) {
    return manifest.client ? `${manifest.version} (v${manifest.client})` : manifest.version;
  }
  return "unavailable";
}

export async function badgeResponse(request, platformKey, { fetchImpl, rawUrl, auth, format = "json" }) {
  const platform = findPlatform(platformKey);
  if (!platform) return null;

  const isSvg = format === "svg";
  const headers = {
    "Content-Type": isSvg ? "image/svg+xml; charset=utf-8" : "application/json; charset=utf-8",
    "Cache-Control": "public, max-age=60, s-maxage=60",
  };
  if (request.method === "HEAD") return new Response(null, { status: 200, headers });

  const [versions, manifest] = await Promise.all([
    fetchVersionsJson(rawUrl("versions.json"), auth, fetchImpl).catch(() => null),
    fetchManifest(rawUrl(`${platform.dir}/ss_${platform.code}.mani`), auth, fetchImpl).catch(() => ({})),
  ]);
  const ver = versions?.platforms?.[platform.verKey] || null;
  const message = formatBadgeMessage(ver, manifest);
  const available = message !== "unavailable";

  if (isSvg) {
    const svg = renderBadgeSvg({
      label: platform.name,
      message,
      color: available ? "#2ea44f" : "#9f9f9f",
      icon: PLATFORM_ICONS[platform.code] || "",
    });
    return new Response(svg, { status: 200, headers });
  }

  return new Response(
    JSON.stringify({
      schemaVersion: 1,
      label: platform.name,
      message,
      color: available ? "brightgreen" : "lightgrey",
      cacheSeconds: 300,
    }),
    { status: 200, headers },
  );
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function safeGitHubUrl(rawUrl, fallback) {
  try {
    const u = new URL(rawUrl);
    if (u.protocol === "https:" && u.hostname === "github.com") {
      return u.href;
    }
  } catch {
    // ignore invalid URL
  }
  return fallback;
}

function formatUtcTime(isoString) {
  if (!isoString) return "";
  const d = new Date(isoString);
  if (Number.isNaN(d.getTime())) return "";
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())} UTC`;
}

function positiveIntStr(value) {
  return Number.isInteger(value) && value > 0 ? String(value) : null;
}

async function fetchManifest(url, auth, fetchImpl) {
  const res = await fetchImpl(url, {
    headers: auth ? { Authorization: auth } : {},
    redirect: auth ? "manual" : "follow",
    signal: AbortSignal.timeout(5000),
  });
  if (!res.ok) return {};
  const text = await res.text();
  return {
    version: /^\$RES_VER:(\d+)\s*$/m.exec(text)?.[1] || null,
    client: /^\$CLIENT_VER:(\d+(?:\.\d+){1,2})\s*$/m.exec(text)?.[1] || null,
  };
}

async function fetchVersionsJson(url, auth, fetchImpl) {
  const res = await fetchImpl(url, {
    headers: auth ? { Authorization: auth } : {},
    redirect: auth ? "manual" : "follow",
    signal: AbortSignal.timeout(5000),
  });
  if (!res.ok) return null;
  const data = await res.json();
  if (!data || typeof data !== "object") return null;
  const releaseVersion = typeof data.release_version === "string" && /^\d{12}$/.test(data.release_version)
    ? data.release_version
    : null;
  const platforms = {};
  if (data.platforms && typeof data.platforms === "object") {
    for (const p of PLATFORMS) {
      const entry = data.platforms[p.verKey];
      if (entry && typeof entry === "object") {
        platforms[p.verKey] = {
          cn: positiveIntStr(entry.cn),
          intl: positiveIntStr(entry.intl),
        };
      }
    }
  }
  return { releaseVersion, platforms };
}

async function fetchGitHubCiStatus({ githubRepo, githubWorkflow, githubToken, fetchImpl }) {
  const fallbackUrl = `https://github.com/${githubRepo}/actions/workflows/${encodeURIComponent(githubWorkflow)}`;
  const apiUrl = `https://api.github.com/repos/${githubRepo}/actions/workflows/${encodeURIComponent(githubWorkflow)}/runs?per_page=1`;
  const headers = {
    Accept: "application/vnd.github+json",
    "User-Agent": "stellasora-patch-proxy",
    "X-GitHub-Api-Version": "2022-11-28",
  };
  if (githubToken) {
    headers.Authorization = `Bearer ${githubToken}`;
  }

  const res = await fetchImpl(apiUrl, {
    headers,
    signal: AbortSignal.timeout(5000),
  });
  if (!res.ok) {
    return { tone: "", label: "CI 状态不可用", url: fallbackUrl, updatedAt: "" };
  }
  const payload = await res.json();
  const run = payload?.workflow_runs?.[0];
  if (!run) {
    return { tone: "", label: "暂无构建记录", url: fallbackUrl, updatedAt: "" };
  }

  const [tone, label] =
    run.status === "completed"
      ? COMPLETED_STATES.get(run.conclusion) || ["", "已完成"]
      : ACTIVE_STATES.get(run.status) || ["busy", "运行中"];

  return {
    tone,
    label,
    url: safeGitHubUrl(run.html_url, fallbackUrl),
    updatedAt: formatUtcTime(run.updated_at || run.created_at),
  };
}

export async function statusPage(
  request,
  {
    fetchImpl,
    origin,
    cnbRepoUrl = "https://cnb.cool/undefined-ux/stellasora-cn-uncensor",
    iosMitmTag = "ios-mitm",
    windowsHelperTag = "windows-helper",
    androidHelperTag = "android-helper",
    githubRepo = "undefined-ux/stellasora-cn-uncensor",
    githubWorkflow,
    githubToken,
    rawUrl,
    auth,
  },
) {
  const headers = {
    "Content-Type": "text/html; charset=utf-8",
    "Cache-Control": "private, max-age=30",
    Vary: "User-Agent",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'",
  };
  if (request.method === "HEAD") return new Response(null, { headers });

  const defaultPlatform = detectDefaultPlatform(request.headers.get("User-Agent"));
  const fallbackCiUrl = `https://github.com/${githubRepo}/actions/workflows/${encodeURIComponent(githubWorkflow)}`;
  const [ci, versions, ...manifests] = await Promise.all([
    fetchGitHubCiStatus({ githubRepo, githubWorkflow, githubToken, fetchImpl }).catch(() => ({
      tone: "",
      label: "CI 状态不可用",
      url: fallbackCiUrl,
      updatedAt: "",
    })),
    fetchVersionsJson(rawUrl("versions.json"), auth, fetchImpl).catch(() => null),
    ...PLATFORMS.map((p) =>
      fetchManifest(rawUrl(`${p.dir}/ss_${p.code}.mani`), auth, fetchImpl).catch(() => ({})),
    ),
  ]);

  const patchServerUrl = `${origin.replace(/\/+$/, "")}/patch`;
  const configJson = JSON.stringify({ PatchResServerUrl: patchServerUrl });
  const configSnippet = escapeHtml(JSON.stringify({ PatchResServerUrl: patchServerUrl }, null, 2));
  const iosMitmSnippet = escapeHtml(
    `STELLA_CONFIG_JSON='${configJson}' mitmdump -s helper/ios-mitm/stella_manifest_mitm.py -p 8080`,
  );

  const helperLinks = buildHelperLinks({
    cnbRepoUrl,
    githubRepo,
    windowsHelperTag,
    androidHelperTag,
    iosMitmTag,
  });
  const mitmDownloadBase = helperLinks.iosMitm.cnbDownloadBase;
  const mitmReleaseUrl = helperLinks.iosMitm.cnbRelease;

  const mitmDownloadsHtml = `<div class="dl-block">
    <div class="dl-head">
      <span class="dl-title">下载 iOS MITM 安装包</span>
      <a class="muted-link" href="${escapeHtml(mitmReleaseUrl)}" target="_blank" rel="noreferrer">查看全部发布 ↗</a>
    </div>
    <div class="dl-grid">
      ${IOS_MITM_PACKAGES.map(
        (pkg) =>
          `<a class="btn-outline" href="${escapeHtml(`${mitmDownloadBase}/${pkg.file}`)}"><span>${escapeHtml(pkg.label)}</span><span class="dl-ext">↓</span></a>`,
      ).join("")}
    </div>
  </div>`;

  const renderAppDownloads = (p) => {
    const helper = p.helperKey ? helperLinks[p.helperKey] : null;
    if (!helper) return "";
    return `<div class="dl-block">
      <div class="dl-head">
        <span class="dl-title">推荐：下载 ${escapeHtml(p.name)} 补丁助手 App</span>
        <span class="dl-links">
          <a class="muted-link" href="${escapeHtml(helper.cnbRelease)}" target="_blank" rel="noreferrer">CNB 发布页 ↗</a>
          <a class="muted-link" href="${escapeHtml(helper.githubRelease)}" target="_blank" rel="noreferrer">GitHub 发布页 ↗</a>
        </span>
      </div>
      <p class="dl-desc">${escapeHtml(p.helperDesc)}</p>
      <div class="dl-grid">
        <a class="btn-outline" href="${escapeHtml(helper.cnbDownload)}" target="_blank" rel="noreferrer"><span>CNB Release（国内推荐）</span><span class="dl-ext">↓</span></a>
        <a class="btn-outline" href="${escapeHtml(helper.githubDownload)}" target="_blank" rel="noreferrer"><span>GitHub Release</span><span class="dl-ext">↓</span></a>
      </div>
    </div>`;
  };

  const tabInputs = PLATFORMS.map(
    (p) =>
      `<input class="tab-radio" type="radio" name="platform-tab" id="tab-${p.code}"${p.code === defaultPlatform ? " checked" : ""}>`,
  ).join("");

  const tabTriggers = PLATFORMS.map((p, idx) => {
    const m = manifests[idx] || {};
    const v = versions?.platforms?.[p.verKey] || {};
    const verText = m.version ? escapeHtml(m.version) : "暂不可用";
    const subText = v.cn || v.intl ? `CN ${escapeHtml(v.cn || "—")} · INTL ${escapeHtml(v.intl || "—")}` : p.badge;
    return `<label class="tab-trigger" for="tab-${p.code}" data-tab="${p.code}">
      <span class="trigger-row">
        <span class="trigger-name">${p.name}</span>
        <span class="trigger-badge">${p.badge}</span>
      </span>
      <span class="trigger-ver${m.version ? "" : " muted"}">${verText}</span>
      <span class="trigger-sub">${subText}</span>
    </label>`;
  }).join("");

  const tabPanels = PLATFORMS.map((p, idx) => {
    const m = manifests[idx] || {};
    const v = versions?.platforms?.[p.verKey] || {};
    const routePath = `patch/${p.code}/ss_${p.code}.mani`;
    const patchVerCell = m.version
      ? `<a href="/${routePath}" aria-label="${p.name} 资源清单 ${escapeHtml(m.version)}">${escapeHtml(m.version)} ↗</a>`
      : `<span class="muted">暂不可用</span>`;
    const stepsHtml = p.steps.map((s) => `<li>${s}</li>`).join("");
    const appDownloadsHtml = renderAppDownloads(p);
    const manualHeadingHtml = appDownloadsHtml ? `<div class="code-label">或手动配置 client_config.ini</div>` : "";
    const extraHtml = p.mitm
      ? `${mitmDownloadsHtml}<div class="code-label">手动使用脚本（已安装 mitmproxy）</div><pre><code>${iosMitmSnippet}</code></pre>`
      : `<div class="code-label">client_config.ini</div><pre><code>${configSnippet}</code></pre>`;

    return `<section class="card panel" data-panel="${p.code}" aria-label="${p.name} 详情与使用说明">
      <div class="card-header">
        <div>
          <h2>${p.name}</h2>
          <p class="card-desc">清单路由 <code>/${routePath}</code></p>
        </div>
        ${m.version ? `<a class="btn-outline btn-sm" href="/${routePath}">查看清单 ↗</a>` : ""}
      </div>

      <div class="stat-grid">
        <div class="stat">
          <span class="stat-label">补丁版本 ($RES_VER)</span>
          <strong class="stat-val">${patchVerCell}</strong>
        </div>
        <div class="stat">
          <span class="stat-label">客户端版本</span>
          <strong class="stat-val">${escapeHtml(m.client || "—")}</strong>
        </div>
        <div class="stat">
          <span class="stat-label">国服版本 (CN)</span>
          <strong class="stat-val">${escapeHtml(v.cn || "—")}</strong>
        </div>
        <div class="stat">
          <span class="stat-label">国际服版本 (INTL)</span>
          <strong class="stat-val">${escapeHtml(v.intl || "—")}</strong>
        </div>
      </div>

      <div class="divider"></div>

      <div class="card-body">
        <h3>${p.name} 使用说明</h3>
        ${appDownloadsHtml}
        ${manualHeadingHtml}
        <ol class="steps">${stepsHtml}</ol>
        ${extraHtml}
        <p class="callout">${escapeHtml(p.note)}</p>
      </div>
    </section>`;
  }).join("");

  const releaseBadge = versions?.releaseVersion
    ? `<span class="badge">Release ${escapeHtml(versions.releaseVersion)}</span>`
    : "";

  return new Response(`<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="alternate" type="text/plain" href="/llm.txt" title="LLM Guide">
<title>Stella Sora · 补丁状态与使用说明</title>
<style>
*,*::before,*::after{box-sizing:border-box}
:root{
  --bg:#09090b;
  --card:#09090b;
  --muted-bg:#18181b;
  --accent-bg:#27272a;
  --border:#27272a;
  --border-strong:#3f3f46;
  --fg:#fafafa;
  --muted-fg:#a1a1aa;
  --ok:#22c55e;
  --bad:#ef4444;
  --busy:#f59e0b;
  --radius:8px;
}
body{
  margin:0;min-height:100vh;background:var(--bg);color:var(--fg);
  font:14px/1.6 -apple-system,BlinkMacSystemFont,"Inter","Segoe UI",Roboto,sans-serif;
  -webkit-font-smoothing:antialiased;
}
main{width:min(820px,92%);margin:0 auto;padding:clamp(28px,6vh,64px) 0 48px}
a{color:var(--fg);text-decoration:none}
a:hover{text-decoration:underline}
code{
  font-family:ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace;font-size:.86em;
  background:var(--muted-bg);border:1px solid var(--border);color:#e4e4e7;
  padding:1px 5px;border-radius:5px;
}

.topbar{
  display:flex;align-items:flex-start;justify-content:space-between;gap:16px;flex-wrap:wrap;
  padding-bottom:20px;margin-bottom:20px;border-bottom:1px solid var(--border);
}
.title-row{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
h1{margin:0;font-size:clamp(22px,3.5vw,28px);font-weight:600;letter-spacing:-.025em;line-height:1.2}
.subtitle{margin:6px 0 0;font-size:13px;color:var(--muted-fg)}
.badge{
  display:inline-flex;align-items:center;height:22px;padding:0 9px;border-radius:9999px;
  border:1px solid var(--border);background:var(--muted-bg);color:#d4d4d8;
  font-size:12px;font-weight:500;font-variant-numeric:tabular-nums;
}

.ci-box{
  display:flex;flex-direction:column;align-items:flex-end;gap:4px;
  padding:10px 14px;border-radius:var(--radius);border:1px solid var(--border);background:var(--muted-bg);
  min-width:184px;
}
.ci-meta{display:flex;align-items:center;gap:8px;font-size:12px;color:var(--muted-fg)}
.ci-status{display:inline-flex;align-items:center;gap:7px;font-size:14px;font-weight:500}
.ci-status::before{content:"";width:7px;height:7px;border-radius:9999px;background:var(--muted-fg)}
.ci-status.ok::before{background:var(--ok)}
.ci-status.bad::before{background:var(--bad)}
.ci-status.busy::before{background:var(--busy)}
.ci-time{font-size:11px;color:var(--muted-fg);font-variant-numeric:tabular-nums}

.tabs{position:relative}
.tab-radio{position:absolute;opacity:0;pointer-events:none}
.tabs-list{
  display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px;
  padding:4px;border-radius:10px;background:var(--muted-bg);border:1px solid var(--border);
  margin-bottom:16px;
}
.tab-trigger{
  display:flex;flex-direction:column;gap:3px;padding:10px 12px;border-radius:7px;
  border:1px solid transparent;cursor:pointer;color:var(--muted-fg);
  transition:background-color .14s ease,border-color .14s ease,color .14s ease;
}
.tab-trigger:hover{color:var(--fg);background:rgba(255,255,255,.03)}
.trigger-row{display:flex;align-items:center;justify-content:space-between;gap:8px}
.trigger-name{font-size:14px;font-weight:600;color:inherit}
.trigger-badge{
  font-size:11px;font-weight:500;padding:0 6px;border-radius:4px;
  border:1px solid var(--border);color:var(--muted-fg);
}
.trigger-ver{font-size:15px;font-weight:600;font-variant-numeric:tabular-nums;color:var(--fg)}
.trigger-sub{font-size:11px;color:var(--muted-fg);font-variant-numeric:tabular-nums}
.muted{color:var(--muted-fg)}

#tab-win:checked ~ .tabs-list label[data-tab="win"],
#tab-and:checked ~ .tabs-list label[data-tab="and"],
#tab-ios:checked ~ .tabs-list label[data-tab="ios"]{
  background:var(--bg);border-color:var(--border-strong);color:var(--fg);
  box-shadow:0 1px 2px rgba(0,0,0,.4);
}

.card{
  border-radius:10px;border:1px solid var(--border);background:var(--card);
}
.panel{display:none}
#tab-win:checked ~ .panels .panel[data-panel="win"],
#tab-and:checked ~ .panels .panel[data-panel="and"],
#tab-ios:checked ~ .panels .panel[data-panel="ios"]{display:block}

.card-header{
  display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;
  padding:20px 22px 16px;
}
.card-header h2{margin:0;font-size:17px;font-weight:600;letter-spacing:-.015em}
.card-desc{margin:4px 0 0;font-size:13px;color:var(--muted-fg)}

.stat-grid{
  display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:1px;
  background:var(--border);border-top:1px solid var(--border);border-bottom:1px solid var(--border);
}
.stat{padding:14px 18px;background:var(--bg)}
.stat-label{display:block;font-size:12px;color:var(--muted-fg);margin-bottom:4px}
.stat-val{display:block;font-size:14px;font-weight:600;font-variant-numeric:tabular-nums;word-break:break-all}

.divider{display:none}
.card-body{padding:20px 22px 22px}
.card-body h3{margin:0 0 12px;font-size:14px;font-weight:600;color:var(--fg)}
.steps{margin:0 0 16px;padding-left:20px;color:#d4d4d8}
.steps li{margin:7px 0}

.dl-block{margin:12px 0 18px}
.dl-head{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:6px}
.dl-title{font-size:13px;font-weight:500;color:var(--fg)}
.dl-links,.footer-links{display:inline-flex;align-items:center;gap:12px;flex-wrap:wrap}
.dl-desc{margin:0 0 10px;font-size:12.5px;color:var(--muted-fg)}
.muted-link{font-size:12px;color:var(--muted-fg)}
.muted-link:hover{color:var(--fg)}
.dl-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}

.btn-outline{
  display:inline-flex;align-items:center;justify-content:space-between;gap:8px;
  height:36px;padding:0 12px;border-radius:6px;border:1px solid var(--border);
  background:var(--bg);color:var(--fg);font-size:13px;font-weight:500;
  transition:background-color .14s ease,border-color .14s ease;
}
.btn-outline:hover{background:var(--muted-bg);border-color:var(--border-strong);text-decoration:none}
.btn-sm{height:32px;padding:0 10px;font-size:12px}
.dl-ext{color:var(--muted-fg);font-size:12px}

.code-label{font-size:12px;color:var(--muted-fg);margin-bottom:6px;font-weight:500}
pre{
  margin:0 0 14px;padding:12px 14px;border-radius:var(--radius);overflow:auto;
  background:var(--muted-bg);border:1px solid var(--border);
}
pre code{border:none;background:none;padding:0;font-size:12.5px;color:#e4e4e7}
.callout{
  margin:0;padding:10px 12px;border-radius:var(--radius);
  border:1px solid var(--border);background:var(--muted-bg);
  font-size:12.5px;color:var(--muted-fg);
}

footer{
  display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;
  margin-top:18px;font-size:12px;color:var(--muted-fg);
}
@media(max-width:680px){
  .tabs-list{grid-template-columns:1fr}
  .stat-grid{grid-template-columns:repeat(2,minmax(0,1fr))}
  .dl-grid{grid-template-columns:1fr}
  .ci-box{align-items:flex-start;width:100%}
}
</style></head>
<body><main>
  <header class="topbar">
    <div>
      <div class="title-row">
        <h1>Stella Sora 补丁状态</h1>
        ${releaseBadge}
      </div>
      <p class="subtitle">已根据当前设备自动定位对应平台，点击标签页可切换查看其他平台版本与用法。</p>
    </div>
    <div class="ci-box">
      <div class="ci-meta"><a class="muted-link" href="${escapeHtml(ci.url)}" target="_blank" rel="noreferrer">GitHub Actions ↗</a></div>
      <strong class="ci-status ${ci.tone}">${escapeHtml(ci.label)}</strong>
      ${ci.updatedAt ? `<span class="ci-time">${escapeHtml(ci.updatedAt)}</span>` : ""}
    </div>
  </header>

  <div class="tabs">
    ${tabInputs}
    <div class="tabs-list" role="tablist" aria-label="选择平台">${tabTriggers}</div>
    <div class="panels">${tabPanels}</div>
  </div>

  <footer>
    <span>点击补丁版本可直接打开清单文件</span>
    <span class="footer-links">
      <a class="muted-link" href="/llm.txt">llm.txt</a>
      <a class="muted-link" href="/">刷新状态 ↻</a>
    </span>
  </footer>
</main></body></html>`, { headers });
}
