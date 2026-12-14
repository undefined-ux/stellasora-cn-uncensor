const platforms = { win: "Windows", and: "Android", ios: "iOS" };
const states = new Map([
  ["success", ["ok", "构建成功"]], ["error", ["bad", "构建失败"]],
  ["cancel", ["", "已取消"]], ["pending", ["busy", "排队或构建中"]],
  ["running", ["busy", "构建中"]],
]);

async function manifest(url, auth, fetchImpl) {
  const res = await fetchImpl(url, {
    headers: auth ? { Authorization: auth } : {},
    redirect: auth ? "manual" : "follow",
    signal: AbortSignal.timeout(5000),
  });
  if (!res.ok) return {};
  const text = await res.text();
  return {
    version: /^\$RES_VER:(\d+)\s*$/m.exec(text)?.[1],
    client: /^\$CLIENT_VER:(\d+(?:\.\d+){1,2})\s*$/m.exec(text)?.[1],
  };
}

async function latestBuild(history, branch, fetchImpl) {
  // Public CNB history embeds the initial build list in the Next.js page data.
  const res = await fetchImpl(history, { signal: AbortSignal.timeout(5000) });
  if (!res.ok) return null;
  const html = await res.text();
  const json = /<script\b[^>]*\bid="__NEXT_DATA__"[^>]*>([\s\S]*?)<\/script>/.exec(html)?.[1];
  if (!json) return null;
  const builds = JSON.parse(json)?.props?.pageProps?.pipelines;
  if (!Array.isArray(builds)) return null;
  if (!builds.length) return ["", "暂无构建记录"];
  return states.get(builds.find((run) => run.sourceRef === branch)?.status);
}

export async function statusPage(request, { fetchImpl, branch, history, rawUrl, auth }) {
  const headers = {
    "Content-Type": "text/html; charset=utf-8",
    "Cache-Control": "public, max-age=30",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'",
  };
  if (request.method === "HEAD") return new Response(null, { headers });

  history.searchParams.set("sourceRef", branch);
  const [build, ...rows] = await Promise.all([
    latestBuild(history.href, branch, fetchImpl).catch(() => null),
    ...Object.entries(platforms).map(async ([code, name]) => {
      const path = `patch/${code}/ss_${code}.mani`;
      const { version, client } = await manifest(rawUrl(path), auth, fetchImpl).catch(() => ({}));
      return `<tr><th scope="row">${name}</th>
        <td>${version ? `<a href="/${path}" aria-label="${name} 资源清单 ${version}">${version} ↗</a>` : "暂不可用"}</td>
        <td>${client || "—"}</td></tr>`;
    }),
  ]);
  const [tone, label] = build || ["", "CI 状态不可用"];
  return new Response(`<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Stella Sora · 补丁状态</title>
<style>
*{box-sizing:border-box}
body{margin:0;background:radial-gradient(ellipse at 75% 0%,#222448,transparent 60%),#101222;color:#f3f5ff;font:16px/1.6 system-ui,sans-serif;min-height:100vh}
main{width:min(680px,92%);margin:auto;padding:clamp(48px,13vh,140px) 0}
header,footer{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
small{letter-spacing:.2em;color:#b7afff;font-weight:700}
h1{margin:6px 0;font-size:clamp(26px,5vw,36px)}
section{margin:28px 0 16px;border:1px solid #383c57;border-radius:18px;background:#191c30;overflow:hidden}
table{width:100%;border-collapse:collapse;text-align:left;font-variant-numeric:tabular-nums}
th,td{padding:20px clamp(9px,3vw,28px);white-space:nowrap}
thead th,footer{color:#afb5d1;font-weight:400;font-size:13px}
thead{background:#20243c}
tbody tr{border-top:1px solid #313550}
a{color:#c5bfff;text-decoration:none}
a:hover{text-decoration:underline}
p{margin:0;color:#bbc1db;font-size:14px}
strong{display:block;color:#d3d6e6;font-size:16px}
strong:before{content:"";display:inline-block;width:8px;height:8px;margin-right:9px;border-radius:50%;background:currentColor}
.ok{color:#71e7bb}.bad{color:#ff969d}.busy{color:#ffd58b}
@media(max-width:460px){table{font-size:14px}th,td{padding:16px 8px}}
</style></head>
<body><main><header><div><small>✦ STELLA SORA</small><h1>补丁资源状态</h1></div>
<p><a href="${history.href}">最近一次 CI ↗</a><strong class="${tone}">${label}</strong></p></header>
<section><table aria-label="当前部署版本"><thead><tr><th>平台</th><th>资源版本</th><th>客户端版本</th></tr></thead>
<tbody>${rows.join("")}</tbody></table></section>
<footer><span>点击资源版本查看清单</span><a href="/">刷新状态 ↻</a></footer>
</main></body></html>`, { headers });
}
