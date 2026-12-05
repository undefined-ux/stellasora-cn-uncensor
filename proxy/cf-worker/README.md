# Stella Sora Cloudflare Worker Router (`proxy/cf-worker/`)

[![Deploy to Cloudflare](https://deploy.workers.cloudflare.com/button)](https://deploy.workers.cloudflare.com/?url=https://github.com/undefined-ux/stellasora-cn-uncensor/tree/master/proxy/cf-worker)

**重存储、零 CPU 耗时**设计的 Cloudflare Workers 云端反代路由器：

- **全量预生成（只存 Full Patch，不存 Diff，零运行时 CPU 开销）**：
  - 所有完整反和谐 `.unity3d`（`asset--<h12>--<name>`）、预改写并重加密好的 `/meta/and.html`（`meta--<h12>--and.html`）、预改写好的 `ss_and.mani` / `ss_and_add.mani` / `p_*_m.ss_and.mani`（`manifest--<h12>--<name>`）、分片国服目录哈希索引 `cn-folders--<rev>--00.json`..`1f.json` 以及独立 v2 指针 `worker-manifest-v2.json`（schema v2）全部由 GitHub Actions 离线生成并推送至滚动 Release `worker-and-latest`（零信用卡、无限免费存储；发布时采用不可变内容寻址文件名，先上传新产物再原子切换 `worker-manifest-v2.json`，不覆盖旧版 `worker-manifest.json` 且保留上一代 N-1 与旧版 v1 产物供仍在运行或处于 TTL 窗口内的旧 Worker 平稳运行；如果未来启用 R2 并绑定 `PATCH_BUCKET`，Worker 优先读取 R2，R2 故障时自动回退 GitHub 源站）。
  - Worker 运行时**零 AES 加解密、零 Protobuf 编解码、零 MD5 计算、零清单改写、零差分合成**，单次请求 CPU 耗时 `< 1 ms`，完美适配 Cloudflare Workers 免费版 `10 ms` CPU 限制。
- **路由行为**：
  - `/health` 或 `/_router/status` → 查看当前加载版本、存储源及路由统计
  - `/meta/{and,win,ios}.html` → 直接流式返回预加密索引
  - `ss_*.mani` / `p_*_m.*` → 直接流式返回预改写清单
  - 已反和谐资源（含 `p_k_n.<name>`）→ 直接流式返回不可变内容寻址的完整 `.unity3d`（支持 `Range` / `206` / `HEAD` / `ETag`）
  - 未修改官服资源 → 自动按解码后的 UTF-8 文件名查询分片目录哈希索引，补全 `/<ver>/<folder_hash>/` 后返回 `302` 跳转至国服官服 CDN（兼容 `LocalResServerUrl` 扁平路径 `//and/<file>` 及含空格/非 ASCII 文件名，零 Worker 流量消耗）
  - 辅助端点：`/_router/releases/latest`、`/_router/download/<tag>/<asset>`

- **多层熔断与防刷账单保护（按游戏资源 CDN 并发下载特征调优）**：
  - **Cloudflare 原生边缘限流器（免费内置）**：
    - `IP_RATE_LIMITER`：单 IP 每 60 秒限 `2000` 次请求（保障单玩家全量更新/校验数百～上千文件不误伤，同时拦截单 IP 死循环/洪水攻击），超限返回 `429 Too Many Requests`（0 上游请求）。
    - `GLOBAL_CIRCUIT_BREAKER`：单节点全局突发每 60 秒超过 `10000` 次请求自动熔断并进入 `180s` 冷却（容纳维护后数十名玩家并发更新，仅拦截极端异常流量风暴）。
    - `DOWNLOAD_RATE_LIMITER`：`/_router/*` 下载接口单 IP 每 60 秒限 `30` 次，防公开滥用刷流量。
  - **实例级带宽预算与并发熔断**：单实例 60 秒内源站转发流量超过 `4 GiB`（`WINDOW_MAX_ORIGIN_BYTES`，整套全量补丁约 768 MiB，可同时承接 5+ 满速全量下载）或同时并发源站拉取超过 `64`（`MAX_CONCURRENT_ORIGIN_FETCHES`）自动熔断 `180s`。
  - **紧急一键开关 & 降级动作**：环境变量 `EMERGENCY_BYPASS="true"` 可立即切断全部源站拉取；`CIRCUIT_BREAKER_ACTION` 默认 `"503"`（带 `Retry-After` 让游戏客户端退避重试，避免返回错 MD5 文件），也可按需切换 `"cn-fallback"`。
  - **免费计划天然封顶**：当前账户为 Workers 免费版（100,000 req/day 硬上限、10 ms CPU 硬上限，超限自动停服不会产生超额计费）。

## 自动部署配置

- **数据/补丁自动更新（免配置全自动）**：每次 `Update Android Patches & Release` 运行后自动刷新 `worker-and-latest`，Worker 在 `120s` 内自动加载新版本，无需重新部署代码。
- **Worker 代码自动部署**：
  1. **GitHub Actions 自动部署（本仓库推荐）**：由于本仓库采用 **SHA-256 Git 对象格式**，Cloudflare Workers Builds 原生 Git 拉取目前会在 `Cloning repository...` 阶段失败（`Fetching repository failed`）。推荐断开 Cloudflare 控制台中的 Git 触发器，改用内置工作流 [.github/workflows/deploy-worker.yml](../../.github/workflows/deploy-worker.yml)（已使用支持 SHA-256 的 `actions/checkout@v6`，并排除 `*.md` 文档改动）：
     - 在仓库 `Settings → Secrets and variables → Actions` 配置 `CLOUDFLARE_API_TOKEN`（需含目标 Worker 的 `Individual Workers Editor` 或 `Workers Scripts: Edit` 权限）与 `CLOUDFLARE_ACCOUNT_ID`。
     - 推送 `proxy/cf-worker/` 代码改动或手动触发 `workflow_dispatch` 即可自动测试、类型检查并部署。
  2. **Deploy to Cloudflare 按钮 / Workers Builds（适用于标准 SHA-1 Fork 或克隆仓库）**：
     - 点击上方 **Deploy to Cloudflare** 按钮（已通过 `tree/master/proxy/cf-worker` 限定子目录）；若部署页按整个仓库导入，请手动将 **Root directory** 改为 `proxy/cf-worker`、**Build watch paths（监控目录）** 改为 `proxy/cf-worker/*`。
     - 手动在 Cloudflare 控制台 → **Workers & Pages** → **Settings → Build → Connect Git** 配置触发器时：
       - **Branch**：`master`
       - **Root directory**：`proxy/cf-worker`
       - **Build watch paths（`path_includes`）**：`proxy/cf-worker/*`（可按需在 `path_excludes` 排除 `proxy/cf-worker/README.md`）
       - **Deploy command**：`npx wrangler deploy`

## 本地测试

```bash
cd proxy/cf-worker
npm test
```
