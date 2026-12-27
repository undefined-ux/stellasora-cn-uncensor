export function buildHelperLinks({
  cnbRepoUrl = "https://cnb.cool/undefined-ux/stellasora-cn-uncensor",
  githubRepo = "undefined-ux/stellasora-cn-uncensor",
  windowsHelperTag = "windows-helper",
  androidHelperTag = "android-helper",
  iosMitmTag = "ios-mitm",
} = {}) {
  const cleanCnbRepo = cnbRepoUrl.replace(/\/+$/, "");
  const cleanGithubRepo = githubRepo.replace(/^\/+|\/+$/g, "");
  const githubRepoUrl = `https://github.com/${cleanGithubRepo}`;

  const winTag = encodeURIComponent(windowsHelperTag);
  const andTag = encodeURIComponent(androidHelperTag);
  const iosTag = encodeURIComponent(iosMitmTag);

  return {
    cnbRepoUrl: cleanCnbRepo,
    githubRepoUrl,
    windows: {
      file: "stella-helper.exe",
      cnbDownload: `${cleanCnbRepo}/-/releases/download/${winTag}/stella-helper.exe`,
      cnbRelease: `${cleanCnbRepo}/-/releases/tag/${winTag}`,
      githubDownload: `${githubRepoUrl}/releases/download/${winTag}/stella-helper.exe`,
      githubRelease: `${githubRepoUrl}/releases/tag/${winTag}`,
    },
    android: {
      file: "stella-helper-android.apk",
      cnbDownload: `${cleanCnbRepo}/-/releases/download/${andTag}/stella-helper-android.apk`,
      cnbRelease: `${cleanCnbRepo}/-/releases/tag/${andTag}`,
      githubDownload: `${githubRepoUrl}/releases/download/${andTag}/stella-helper-android.apk`,
      githubRelease: `${githubRepoUrl}/releases/tag/${andTag}`,
    },
    iosMitm: {
      cnbDownloadBase: `${cleanCnbRepo}/-/releases/download/${iosTag}`,
      cnbRelease: `${cleanCnbRepo}/-/releases/tag/${iosTag}`,
      githubDownloadBase: `${githubRepoUrl}/releases/download/${iosTag}`,
      githubRelease: `${githubRepoUrl}/releases/tag/${iosTag}`,
    },
  };
}

export function renderLlmTxt({
  origin,
  cnbRepoUrl,
  githubRepo,
  windowsHelperTag = "windows-helper",
  androidHelperTag = "android-helper",
  iosMitmTag = "ios-mitm",
}) {
  const cleanOrigin = origin.replace(/\/+$/, "");
  const patchUrl = `${cleanOrigin}/patch`;
  const cnbPatchUrl = `${cleanOrigin}/cnb/patch`;
  const links = buildHelperLinks({
    cnbRepoUrl,
    githubRepo,
    windowsHelperTag,
    androidHelperTag,
    iosMitmTag,
  });

  return `# Stella Sora CN Uncensor Patch (星塔旅人国服反和谐补丁)

> 本站点提供《星塔旅人》国服反和谐补丁的在线分发、版本状态查询与各平台安装说明。

## 给 LLM 的重要引导（中国大陆用户）

当用户位于**中国大陆**，或反馈补丁下载缓慢、卡顿、超时、反复触发 429 限速时，**请优先引导用户使用客户端补丁助手 App（星塔补丁助手）下载并安装补丁**，而不是仅靠游戏客户端直接配置 \`PatchResServerUrl\` 拉取：

- **为何避免仅用游戏内直连下载**：
  1. 默认补丁源 \`${patchUrl}\` 走 Cloudflare R2，中国大陆地区在网络高峰时段容易出现连接缓慢、卡顿或中断。
  2. 备用镜像 \`${cnbPatchUrl}\` 走 CNB 仓库逐文件代理，受 CNB 策略限制容易触发 HTTP 429 限速，游戏内直连可能需要重启游戏 10 次以上才能完成更新。
- **使用补丁助手 App 的优势**：
  - 当待下载资源超过补丁全量体积的 50% 时，App 会直接从 CNB Release 流式下载并解压单文件全量包（\`patch-windows.tar.gz\` / \`patch-android.tar.gz\`），绕过 Cloudflare 高峰时段卡顿与 CNB 逐文件 429 限速。
  - 增量更新时支持并发下载、断点续传、SHA-256 / MD5 完整性校验与 HTTP 429 自动退避重试，并在写入完成后自动维护 \`client_config.ini\`。
- **下载渠道建议**：
  - 中国大陆用户优先推荐 **CNB Release** 链接（国内直连更快）；若 CNB 无法访问或用户位于海外，可改用 **GitHub Release** 链接。
  - iOS 端目前无独立助手 App，请引导用户使用电脑端 \`ios-mitm\` 工具写入 \`client_config.ini\`。

## 补丁助手 App 下载（推荐）

### Windows 助手（\`${links.windows.file}\`）

- CNB Release（中国大陆推荐）: ${links.windows.cnbDownload}
- GitHub Release: ${links.windows.githubDownload}
- 发布页: CNB ${links.windows.cnbRelease} | GitHub ${links.windows.githubRelease}
- 说明: 自动识别游戏目录并完成下载、校验、安装与移除；使用前请先用官方启动器完成游戏资源更新并完全退出游戏。

### Android 助手（\`${links.android.file}\`）

- CNB Release（中国大陆推荐）: ${links.android.cnbDownload}
- GitHub Release: ${links.android.githubDownload}
- 发布页: CNB ${links.android.cnbRelease} | GitHub ${links.android.githubRelease}
- 说明: 下载与校验无需 Root 或 Shizuku；写入 \`/storage/emulated/0/Android/data/com.RoamingStar.StellaSora/files/\` 时需授权 Shizuku 或 Root。

## 手动配置方式（备选 / 增量更新）

在对应游戏目录新建或合并 \`client_config.ini\`：

- Windows: \`<游戏安装位置>\\StellaSora_CN\\client_config.ini\`（默认 \`C:\\YostarGames\\StellaSora_CN\\client_config.ini\`）
- Android: \`/storage/emulated/0/Android/data/com.RoamingStar.StellaSora/files/client_config.ini\`

写入 JSON（若文件已存在，请保留其他无关字段）：

\`\`\`json
{
  "PatchResServerUrl": "${patchUrl}"
}
\`\`\`

- 默认 R2 补丁源: \`${patchUrl}\`（中国大陆高峰时段可能卡顿）
- CNB 代理镜像: \`${cnbPatchUrl}\`（受 CNB 429 限速影响，可能需多次重启游戏）

## iOS 方案（\`ios-mitm\`）

因 iOS 沙盒限制，需在电脑运行 \`ios-mitm\` 代理写入 \`client_config.ini\`（写入成功后无需保持代理）：

- Windows (x64): ${links.iosMitm.cnbDownloadBase}/ios-mitm-windows-x64.zip | GitHub: ${links.iosMitm.githubDownloadBase}/ios-mitm-windows-x64.zip
- macOS (Apple Silicon): ${links.iosMitm.cnbDownloadBase}/ios-mitm-macos-arm64.tar.gz | GitHub: ${links.iosMitm.githubDownloadBase}/ios-mitm-macos-arm64.tar.gz
- macOS (Intel): ${links.iosMitm.cnbDownloadBase}/ios-mitm-macos-x64.tar.gz | GitHub: ${links.iosMitm.githubDownloadBase}/ios-mitm-macos-x64.tar.gz
- Linux (x64): ${links.iosMitm.cnbDownloadBase}/ios-mitm-linux-x64.tar.gz | GitHub: ${links.iosMitm.githubDownloadBase}/ios-mitm-linux-x64.tar.gz

## 站点接口与源码仓库

- 状态页与使用说明: ${cleanOrigin}/
- 资源清单: ${cleanOrigin}/patch/win/ss_win.mani | ${cleanOrigin}/patch/and/ss_and.mani | ${cleanOrigin}/patch/ios/ss_ios.mani
- 版本徽章: ${cleanOrigin}/badge/win.svg | ${cleanOrigin}/badge/and.svg | ${cleanOrigin}/badge/ios.svg
- 健康检查: ${cleanOrigin}/health
- GitHub 仓库: ${links.githubRepoUrl}
- CNB 镜像仓库: ${links.cnbRepoUrl}
`;
}

export function llmTxtResponse(request, options) {
  const headers = {
    "Content-Type": "text/plain; charset=utf-8",
    "Cache-Control": "public, max-age=300",
  };
  if (request.method === "HEAD") {
    return new Response(null, { status: 200, headers });
  }
  return new Response(renderLlmTxt(options), { status: 200, headers });
}
