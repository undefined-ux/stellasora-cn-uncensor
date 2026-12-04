# Stella Sora CN Uncensor

面向《星塔旅人》（Stella Sora）国服的**非侵入式自动化反和谐资源路由方案**，提供完整的 **Android 本地反向代理客户端**、**Cloudflare Worker 零 CPU 耗时云端反代路由器** 与 **自动化差异检测/补丁构建与发布流水线**。

通过游戏原生的配置机制（`LocalResServerUrl`）接管资源 CDN 请求，**无需修改游戏 APK、无需替换或解包本地安装文件**，即可实现国服资源的透明反和谐与自动追更。

[![Deploy to Cloudflare](https://deploy.workers.cloudflare.com/button)](https://deploy.workers.cloudflare.com/?url=https://github.com/undefined-ux/stellasora-cn-uncensor/tree/master/proxy/cf-worker)

> [!NOTE]
> 工具为在 OpenAI 和 Google 星塔许愿出的神器，对边缘情况考虑可能不足。
>
> 考虑到 Cloudflare Free Tier 的限制（`100,000 req/day`，超限自动停服不扣费），可能存在超出免费额度导致的服务不可用，推荐点击上方按钮自行部署或等待额度恢复。

## Usage

### CF Worker

> [!TIP]
> 由于未配置自定义域名，可能存在 CF Worker 在部分区域被阻断现象，需自行处理。

Android 官服需要在本地 `/sdcard/Android/data/com.RoamingStar.StellaSora/files/client_config.ini` 写入：

```json
{"LocalResServerUrl":"https://stellasora-cn-uncensor-router.undefined-1.workers.dev"}
```

b服、PC端理论同理 替换文件内容到对应文件即可
> 推荐点击页首 **Deploy to Cloudflare** 按钮部署到**你自己的 Cloudflare 免费账户**（零信用卡、零 R2、内置多层限流与熔断、自动追踪本仓库 `worker-and-latest` 预生成完整补丁源），并将上面的地址替换为你的 Worker 域名。

### App

> [!WARNING]
> 需要保证网络环境可访问 [悠星台服 CDN](https://nova-static.stargazer-games.com)。

安装 App 后，使用 [Shizuku](https://github.com/rikkaapps/shizuku) / Root 授权后自动写入配置文件，或使用文件管理器打开 `/sdcard/Android/data/com.RoamingStar.StellaSora/files/client_config.ini` 写入：

```json
{"LocalResServerUrl":"http://127.0.0.1:5123"}
```

---

## 工作原理与整体架构

```mermaid
flowchart LR
    Game["国服客户端<br/>(LocalResServerUrl)"]

    subgraph ModeA["方案 A：Android 本地反代 App (127.0.0.1:5123)"]
        AppProxy["ReverseProxyServer<br/>+ 动态改写 /meta & .mani<br/>+ SSPATCH1/BSDIFF40 实时合成"]
    end

    subgraph ModeB["方案 B：个人 Cloudflare Worker 云端路由"]
        CFWorker["CF Worker (零 CPU < 1ms)<br/>+ 边缘限流 / 字节预算熔断"]
    end

    CNCDN["国服官服 CDN<br/>(nova-static.yostar.cn)"]
    IntlCDN["国际服官服 CDN<br/>(nova-static.stargazer-games.com)"]
    GHOrigin["GitHub Releases 滚动源<br/>(worker-and-latest / 可选 R2)"]

    Game -->|"本地回环"| AppProxy
    Game -->|"HTTPS 云端"| CFWorker

    AppProxy -->|"未和谐资源: 直接透传"| CNCDN
    AppProxy -->|"可直接复用资源 (alias)"| IntlCDN

    CFWorker -->|"未和谐资源: 302 跳转 (零流量)"| CNCDN
    CFWorker -->|"预生成 /meta、清单与完整 .unity3d"| GHOrigin
```

---

## 两种使用方案对比与快速上手

| 对比维度 | 方案 A：Android 本地反代客户端（推荐 Android 玩家） | 方案 B：个人 Cloudflare Worker（推荐跨端 / 免后台） |
| :--- | :--- | :--- |
| **运行位置** | 手机本地 `127.0.0.1:5123` | 个人 Cloudflare Workers 免费账户 |
| **额度限制** | **无任何云端请求上限** | Free Plan `100,000 次/天`（单人自用极充裕，超限仅停服不扣费） |
| **后台驻留** | 需要保持 App 前台保活服务运行 | **无需手机后台运行**，开机即用 |
| **补丁更新** | APK 内置约 29 MiB 紧凑差分包，随 `app-*` Release 自动更新 | **全自动追更**，上游刷新 `worker-and-latest` 后 120s 内生效 |
| **网络依赖** | 需能访问国际服 CDN（直连复用 `alias` 资源） | 经 Cloudflare 边缘转发（国内建议绑定自定义域名） |

### 方案 A：使用 Android 客户端（推荐）

1. 前往 [Releases](https://github.com/undefined-ux/stellasora-cn-uncensor/releases) 下载最新的 `app-v*` 客户端 `-release.apk` 并安装（要求 Android 12+ / API 32+；同 Release 亦附带 `-debug.apk` 调试版）。
2. 打开 App，启动本地反向代理服务（默认监听 `http://127.0.0.1:5123`）。
3. 在「游戏反代配置」卡片中确认 URL（默认本地地址，也可改为你自建的 Cloudflare Worker 地址），点击 **「写入反代配置」**：
   - 支持 **Root**、**Shizuku**（推荐 Android 14+）、**SAF 系统目录授权**、**直接读写**自动适配，也可点 **「复制 JSON」** 手动写入配置。
4. 按需在「后台保活配置」中授予忽略电池优化与通知权限，随后启动游戏即可。
5. 如需恢复官服直连，点击 **「移除配置」** 即可无损清除 `LocalResServerUrl` 字段。

### 方案 B：一键部署个人 Cloudflare Worker

1. 点击页首的 **Deploy to Cloudflare** 按钮，将 `proxy/cf-worker/` 部署到你的个人 Cloudflare 账号（默认已关联 Git 自动构建，无需配置 R2 或绑定信用卡）。
2. 部署完成后访问 `https://<你的Worker域名>/health` 或 `/_router/status` 确认已加载最新 `worker-and-latest` 版本。
3. 将游戏配置中的 `LocalResServerUrl` 设为你的 Worker 域名（或直接在 Android App 中填入该地址并一键写入）：
   ```json
   {"LocalResServerUrl":"https://<你的Worker域名>"}
   ```
   > 提示：请为自己单独部署，避免多人共用触发免费版 `100,000 次/天` 上限。详细部署、自定义域名与可选 R2 配置见 [proxy/cf-worker/README.md](proxy/cf-worker/README.md)。

---

## 核心功能详解

### 1. Android 本地反向代理客户端（`android/`）

基于 **Kotlin + Jetpack Compose + Miuix UI** 构建的独立 Android 工程（`minSdk = 32`）：

- **高性能本地 HTTP 反向代理（`ReverseProxyServer`）**：
  - 默认监听 `127.0.0.1:5123`，完整支持 `GET` / `HEAD`、`Range` / `206 Partial Content` 断点续传与自定义监听配置。
  - 内置小文件 CDN 缓存（`SmallCdnCache`），降低清单与元数据重复拉取开销。
- **动态资源路由与流式差分引擎（`AndroidResourceRouter` + `DeltaPatcher`）**：
  - 实时加解密国服 `/meta/and.html`（AES-128-CBC + Protobuf）并动态改写 `ss_and.mani` / `ss_and_add.mani` / `p_*_m.*` 清单校验信息。
  - 读取内置 `routes.db` 路由表：未修改资源直透国服 CDN；`action=alias` 资源直接路由至国际服 CDN（零本地落盘）；`action=local` 资源通过内嵌紧凑型 `SSPATCH1`（zlib COPY/INSERT）与纯 JVM 流式 `BSDIFF40` 补丁引擎按需实时合成并校验 MD5。
- **免 Root 多通道游戏配置管理（`GameClientConfigManager` + `ShizukuConfigBridge`）**：
  - 无损合并写入/移除游戏配置中的 `LocalResServerUrl` 字段，保留其余所有 JSON 键值。
  - 自动按需支持 **Root**、**Shizuku（Binder/AIDL 用户服务，适配 Android 14+ 沙盒限制）**、**SAF 系统目录授权**、**直接文件 I/O** 及 **一键复制 JSON**，且支持填入任意本地或云端 Worker URL。
- **后台保活与可观测性（`ProxyForegroundService` + `BootReceiver`）**：
  - 前台常驻通知栏服务 + 运行时长/请求统计面板（支持一键重置）+ 实时请求日志查看器（支持筛选与自动滚动）。
  - 内置忽略电池优化引导、通知权限申请、**CPU 与 Wi-Fi 唤醒锁（WakeLock）** 及**开机自动启动反代**开关。

### 2. Cloudflare Worker 零 CPU 云端路由器（`proxy/cf-worker/`）

面向 Cloudflare Workers 免费额度设计的「重存储、零运行时 CPU」边缘反代路由器：

- **全量预生成、零运行时计算**：
  - 所有完整反和谐 `.unity3d`、预改写重加密的 `/meta/and.html`、预改写清单 `ss_and.mani` / `ss_and_add.mani` / `p_*_m.*` 以及轻量索引 `worker-manifest.json` 均由 GitHub Actions 离线生成并推送到滚动 Release `worker-and-latest`（可选同步至 Cloudflare R2 `PATCH_BUCKET`，启用后优先走 R2）。
  - Worker 运行时**零 AES 加解密、零 Protobuf 解析、零 MD5 计算、零 Diff 合成**，单次请求 CPU `< 1 ms`，轻松满足 Free Plan `10 ms` CPU 限制。
- **内置端点**：
  - `/health`、`/_router/status`：查看当前加载的国服/国际服版本、源站状态、熔断器状态与路由数量。
  - `/meta/{and,win,ios}.html`、`ss_*.mani`、`p_*_m.*`：直接流式返回预渲染索引与清单。
  - 已反和谐资源（含 `p_k_n.<name>`）：流式返回完整 `.unity3d`（支持 `Range` / `206` / `HEAD` / `ETag` 与边缘缓存）。
  - 未修改官服资源：默认返回 `302` 重定向至国服官服 CDN（零 Worker 转发流量）。
  - `/_router/releases/latest`、`/_router/download/<tag>/<asset>`：可选 Release 代理下载辅助接口（可通过 `DISABLE_RELEASE_PROXY="true"` 关闭）。
- **多层边缘限流与防刷熔断保护**：
  - **Cloudflare 免费原生限流绑定**：单 IP 限流 `IP_RATE_LIMITER`（2000 req/60s）、全局突发熔断 `GLOBAL_CIRCUIT_BREAKER`（10000 req/60s）、下载接口限流 `DOWNLOAD_RATE_LIMITER`（30 req/60s）。
  - **实例级字节预算与并发熔断**：单实例 60 秒源站流量超过 `4 GiB`（`WINDOW_MAX_ORIGIN_BYTES`）或同时源站并发超过 `64`（`MAX_CONCURRENT_ORIGIN_FETCHES`）自动进入 `180s` 冷却。
  - **一键急停开关**：`EMERGENCY_BYPASS="true"` 立即切断全部源站拉取；`CIRCUIT_BREAKER_ACTION` 支持 `"503"`（默认，返回 `Retry-After` 避免客户端下错 MD5）或 `"cn-fallback"`。
- **Free Tier 友好（零账单风险）**：Cloudflare Workers Free Plan 为硬封顶制（`100,000 req/day`、`10 ms CPU`、`0.5 GB/day` 日志），超限仅暂停服务并于 `UTC 00:00` 重置，**不会自动升级或扣费**。

### 3. 自动化补丁构建与校验层 `stella-builder`（`proxy/builder/`）

参考 [`xtlr-uncensor`](https://github.com/stephen0128123-coder/xtlr-uncensor) 标准设计的纯 Python（`uv`）多平台自动化构建工具，支持 **`and` / `win` / `ios`** 三端：

- **三类输出模式**：
  - `proxy-delta`（约 29 MiB）：`routes.db` + 紧凑型 `SSPATCH1` 差分（`deltas/*.sspatch`），专供内置进 Android APK 或轻量增量分发。
  - `proxy`：`routes.db` + `alias` 国际服直链 + 仅需改写资源的 `overlays/`。
  - `full-pack`：兼容离线全量包结构（`data/full/*.unity3d` + `routes.db` + `manifest.tsv` + `restore-profile.json`）。
- **精确合成与严格校验**：
  - 自动还原国服/国际服 CDN `BSDIFF40` 增量补丁链；支持 `icon-*` 保留国服 `path_id` 原位纹理替换、Live2D `/noncen/` → `/cen/` 路径改写、抽卡封面与剧情补丁合成。
  - 自动重算 Unity 引擎认可的 **AssetBundle IEEE CRC32**、MD5、SHA-256，并支持 **1-bit 越界篡改负向自检（`--negative-test`）** 与独立回读验证（`verify`）。
- **4 阶段确定性未知差异发现漏斗（`discover`）**：
  - 自动扫描 9 大已知美术包族之外的新增差异 `.unity3d`，输出反向依赖图、`discover-report.{json,md}` 与三联 Diff 热力图。
- **常用子命令速查**：
  - `scan`（扫描差异候选） / `build`（构建补丁） / `verify`（独立回读校验） / `lookup`（查询 `routes.db`） / `discover`（未知差异发现） / `check-update`（对比 CDN 版本变化） / `package-release`（打包 Release 资产与校验和） / `export-worker`（导出零 CPU CF Worker 静态源）。

---

## CI/CD 自动化发布与安全门禁

### 自动化工作流（`.github/workflows/`）

| 工作流 | 触发方式 | 职责 |
| :--- | :--- | :--- |
| [update-android-patches.yml](.github/workflows/update-android-patches.yml) | 每 6 小时定时巡检 + 手动触发 | 自动检测国服/国际服 Android CDN 更新 → 构建并校验 Diff 与 Full 包 → 刷新 `worker-and-latest` 滚动源（可选同步 R2）→ 发布 `patch-and-*` Release → 自动联动构建新版 APK |
| [build-android-apk.yml](.github/workflows/build-android-apk.yml) | 推送 `app-v*` 标签 / 被补丁流联动 / 手动触发 | 拉取最新 Android Diff 资产打入 APK → 运行单元测试、`assembleDebug` 与 `assembleRelease`（使用 `ANDROID_APK_RELEASE_CERT_*` 正式签名）→ 同发 `-release.apk` 与 `-debug.apk` 及 `SHA256SUMS.txt` |
| [deploy-worker.yml](.github/workflows/deploy-worker.yml) | 修改 `proxy/cf-worker/**` 推送 / PR | 运行 Worker 单元测试与 TypeScript 类型检查；配置了 `CLOUDFLARE_API_TOKEN` 时自动部署（默认亦可由 Cloudflare 原生 Git Builds 接管） |
| [builder-ci.yml](.github/workflows/builder-ci.yml) | 修改 `proxy/builder/**` 推送 / PR | 运行 `stella-builder` 全量 `pytest` 单元测试 |
| [secret-scan.yml](.github/workflows/secret-scan.yml) | 全部 Push / PR / 手动触发 | 双重门禁：拦截 `.env` / `.dev.vars` / `*.keystore` 等敏感文件 + 校验和验证版 **Gitleaks v8.30.1** 扫描工作树与提交区间，防止鉴权密钥泄露 |

### Release 标签体系

- **`patch-and-v<GAME_VER>-cn<CN_RES_VER>-intl<INTL_RES_VER>`**：资源补丁正式发布（含 Android Diff zip、Full Pack zip、独立 `routes-android-diff.db` / `routes-android-full.db`、`release-meta.json` 与 `SHA256SUMS.txt`）。
- **`app-v<APP_VER>-cn<CN_RES_VER>`**（或 `app-v<APP_VER>`）：Android 客户端 APK 独立发布（内置对应版本 Diff 资产，同时提供正式签名 `-release.apk` 与 `-debug.apk`）。
- **`worker-and-latest`**（Prerelease 滚动标签）：专供 Cloudflare Worker 读取的零 CPU 预生成完整补丁源。

---

## 仓库结构（Android App 与 Proxy 彻底隔离）

```text
.
├── android/                            # Android 本地反代客户端（独立完整 Gradle 工程）
│   ├── app/
│   ├── gradle/
│   ├── build.gradle.kts
│   ├── settings.gradle.kts
│   └── gradlew
├── proxy/
│   ├── builder/                        # Python 补丁构建、校验、发现漏斗与 Worker 源导出 (stella-builder)
│   └── cf-worker/                      # Cloudflare Worker 零 CPU 耗时云端反代路由器
├── scripts/
│   └── secret-scan.py                  # 本地/CI 敏感文件名拦截与密钥扫描器
├── .githooks/
│   └── pre-commit                      # 本地提交前 Gitleaks / 密钥防泄露门禁 Hook
├── .gitleaks.toml                      # Gitleaks 规则与白名单配置（本地与 CI 共用）
├── .pre-commit-config.yaml             # pre-commit 框架配置
└── .github/workflows/
    ├── update-android-patches.yml      # 定时检查 CDN 更新 -> patch-and-* -> worker-and-latest -> 联动 APK
    ├── build-android-apk.yml           # Android APK 独立构建与 app-* Release 发布
    ├── deploy-worker.yml               # Cloudflare Worker 单元测试、类型检查与可选自动部署
    ├── builder-ci.yml                  # proxy/builder 单元测试 CI
    └── secret-scan.yml                 # Gitleaks 密钥泄露与敏感文件门禁 CI
```

---

## 本地开发与构建

### 0. 启用本地提交密钥门禁（推荐）

```bash
git config core.hooksPath .githooks
```

启用后每次 `git commit` 前都会自动拦截敏感文件（`.env` / `.dev.vars` / `*.keystore` / `*.jks` / `*.pem`）与明文密钥（已安装 `gitleaks` 时优先调用 `gitleaks`，未安装时自动回退至内置 [scripts/secret-scan.py](scripts/secret-scan.py)）。亦支持 `pre-commit install`（已提供 [.pre-commit-config.yaml](.pre-commit-config.yaml)）。

### 1. 构建补丁与 Worker 预生成源（`proxy/builder/`）

```bash
cd proxy/builder
uv sync

# 检查国服/国际服 Android CDN 差异
uv run stella-builder check-update --platform and

# 构建 Android Diff 差分包 (routes.db + deltas/*.sspatch)
uv run stella-builder build --platform and --mode proxy-delta --out-dir out/android-diff --workers 4
uv run stella-builder verify out/android-diff

# 构建 Android 完整 Patch 包 (routes.db + data/full/*.unity3d)
uv run stella-builder build --platform and --mode full-pack --out-dir out/android-full --workers 4
uv run stella-builder verify out/android-full

# 导出零 CPU 耗时 CF Worker 静态源 (meta/ + manifests/ + data/full/ + worker-manifest.json)
uv run stella-builder export-worker --full-dir out/android-full --out-dir out/r2-site

# 运行未知差异发现漏斗
uv run stella-builder discover --platform and --out-dir out/discover-and --workers 4
```

更多命令与数据库表结构参见 [proxy/builder/README.md](proxy/builder/README.md)。

### 2. Cloudflare Worker 路由器（`proxy/cf-worker/`）

```bash
cd proxy/cf-worker
npm test
```

部署、限流参数与可选 R2 配置说明参见 [proxy/cf-worker/README.md](proxy/cf-worker/README.md)。

### 3. 构建 Android 客户端（`android/`）

1. 下载最新 `stellasora-android-diff-*.zip`（或本地构建 `out/android-diff`），将 `routes.db` 与 `deltas/` 解压至 `android/app/src/main/assets/proxy/`。
2. 在 `android/` 目录下执行测试与构建（需要 JDK 25）：

```bash
cd android
./gradlew testDebugUnitTest assembleDebug assembleRelease
```

> 正式签名通过环境变量 `ANDROID_APK_RELEASE_CERT_PATH`、`ANDROID_APK_RELEASE_CERT_ALIAS`、`ANDROID_APK_RELEASE_CERT_PASSWORD` 传入（CI 中读取仓库 Secrets `ANDROID_APK_RELEASE_CERT_BASE64`、`ANDROID_APK_RELEASE_CERT_ALIAS`、`ANDROID_APK_RELEASE_CERT_PASSWORD`；本地未配置时 `assembleRelease` 产出未签名 APK）。

---

## 致谢与免责声明

- 差异判定逻辑、增量补丁还原与资源改写规范参考了 [`xtlr-uncensor`](https://github.com/stephen0128123-coder/xtlr-uncensor)。
- 本项目仅提供反向代理路由工具、自动化构建脚本与配置管理代码，仓库源码**不包含任何游戏版权美术资源**；请仅用于个人学习与合规体验。

## License

本项目采用 [MIT License](LICENSE)。
