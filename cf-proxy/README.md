# Stella Sora Patch Cloudflare Worker Proxy

将游戏的 `PatchResServerUrl` 请求代理到 R2 存储桶或 CNB 仓库：

- `/`：HTML 状态页，显示 GitHub Actions 构建状态、各端补丁版本与 CN/INTL 对应版本，并通过平台 Tab 展示对应端使用说明及 Windows/Android 补丁助手 App（CNB Release 与 GitHub Release）下载链接。页面可缓存 30 秒。
- `/llm.txt` 与 `/llms.txt`：面向 LLM 的纯文本引导文件，说明中国大陆用户优先使用补丁助手 App 以绕过 Cloudflare 高峰时段卡顿与 CNB 429 限速，并附带各平台下载与配置链接。
- `/badge/<platform>.svg` 与 `/badge/<platform>`：直接输出 SVG 徽章或 Shields.io Endpoint JSON（支持 `win` / `windows`、`and` / `android`、`ios`），显示对应平台适配的 CN / INTL 资源版本。
- `/health`：独立的 JSON 健康检查，不访问 CNB。
- `/patch/<platform>/<filename>` 与 `/r2/patch/<platform>/<filename>`：由 Cloudflare URL Rewrite Rule 原子重写至 R2 不可变版本目录 `releases/<version>-<nonce>/patch/<platform>/<filename>`，经 R2 Custom Domain + Cloudflare 边缘缓存直接返回（**不消耗 Worker 请求额度**）。支持 `win`、`and`、`ios`、HEAD 和 Range 续传。此路径不访问 CNB。
- `/cnb/patch/<platform>/<name>.mani`：直接 `302` 重定向至 CNB Raw 地址。
- `/cnb/patch/<platform>/<name>.unity3d`：从 CNB Raw 读取 Git LFS 指针，默认按 `LFS_DIRECT_URL_TEMPLATE` 拼接下载地址并返回 302。未配置模板时调用 Batch API。

## 开通 R2 镜像（免 Worker 原子发布）

1. 在部署 Worker 的同一 Cloudflare 账户中创建 Standard 存储桶 `stellasora-patches`，使用默认管辖区。保持 `r2.dev` 关闭，改为连接 **Custom Domain**（例如 `xtlr.genermanium.top`）。
2. 为避免 `/patch/*` 消耗 Workers 每日 10 万次免费额度，将域名从 Worker Custom Domain 调整为 **R2 Custom Domain + 定向 Worker Routes**：
   - 仅将以下 6 条路径通过 Zone **Worker Routes** 绑定到 `stellasora-patch-proxy`：
     - `xtlr.genermanium.top/`
     - `xtlr.genermanium.top/llm.txt`
     - `xtlr.genermanium.top/llms.txt`
     - `xtlr.genermanium.top/health`
     - `xtlr.genermanium.top/badge/*`
     - `xtlr.genermanium.top/cnb/*`
   - `/patch/*` 与 `/r2/patch/*` 不配置 Worker Route，由 Cloudflare Transform Rules 重写后直接回源 R2 Custom Domain 并命中边缘缓存。
3. 在 Zone **Caching → Cache Rules** 中配置 2 条规则：
   - 清单绕过缓存：`http.host eq "xtlr.genermanium.top" and ends_with(http.request.uri.path, ".mani")` → **Bypass cache**。
   - 补丁资源强缓存：`http.host eq "xtlr.genermanium.top" and starts_with(http.request.uri.path, "/releases/") and ends_with(http.request.uri.path, ".unity3d")` → **Eligible for cache**（沿用源站 `Cache-Control: public, max-age=31536000, immutable`）。
4. 创建两组最小权限凭据并写入 GitHub 仓库 **Settings → Secrets and variables → Actions**：
   - [R2 API Tokens](https://developers.cloudflare.com/r2/api/tokens/)：**Object Read & Write**，范围仅限 `stellasora-patches` 桶。
   - [Cloudflare API Tokens](https://dash.cloudflare.com/profile/api-tokens)：Custom Token，仅授予目标 Zone 的 **Zone → Transform Rules → Edit** 权限。

   | 类型 | 名称 | 内容 |
   | --- | --- | --- |
   | Secret | `R2_ACCESS_KEY_ID` | R2 Access Key ID |
   | Secret | `R2_SECRET_ACCESS_KEY` | R2 Secret Access Key |
   | Secret | `CF_RULESET_TOKEN` | 单 Zone Transform Rules Edit Token |
   | Variable | `CLOUDFLARE_ACCOUNT_ID` | 32 位 Cloudflare Account ID |
   | Variable | `CF_ZONE_ID` | 32 位目标域名 Zone ID |
   | Variable | `CF_PATCH_HOSTNAME` | 可选，默认 `xtlr.genermanium.top` |

5. 在 GitHub Actions 运行 **Sync R2 Patches**。留空 `release_tag` 选择最新正式补丁，也可指定已发布的 `patch-YYYYMMDDHHMM` 版本；勾选 `skip_switch` 可仅完成 R2 上传与远端校验而不切换线上指针。默认分支构建成功后自动运行。
6. 访问 `/patch/win/ss_win.mani` 检查 HTTP 200 与最新 `$RES_VER`，将客户端配置设为：

   ```json
   {
     "PatchResServerUrl": "https://xtlr.genermanium.top/patch"
   }
   ```

   使用自建域名时替换主机名。`/r2/patch` 同样指向 R2；切回 CNB 时把路径改为 `/cnb/patch`。

### 原子同步、缓存和用量

1. **不可变版本目录与增量复用**：每次发布先校验三端归档 SHA-256、清单版本与所有资源的 MD5 和大小，随后写入全新隔离前缀 `releases/<version>-<12hex>/patch/<platform>/<filename>`，绝不原地覆盖线上文件。与当前线上版本内容相同的资源通过 R2 `copy_object` 服务端直拷复用，减少重复上传。
2. **切换前全量远端校验**：全部对象写入后，脚本重新列举 `releases/<version>-<12hex>/` 逐一核对对象数量、大小与 `ETag == MD5`。任何缺失或不一致都会直接中止，不会修改线上指针。
3. **单次原子切换与零缓存污染**：校验通过后通过单次 Cloudflare Rulesets API（`PUT http_request_transform/entrypoint`）原子更新 `stellasora_patch_rewrite` 与 `stellasora_r2_patch_rewrite` 两条规则（保留 Zone 内其他无关规则）。URL Rewrite 先于 Cache 查找生效，新版本自动使用全新的 Cache Key，无需手动 Purge Cache。
4. **延迟回收与安全峰值**：发布切换后保留上一线上版本作为边缘传播缓冲与快速回滚兜底，直到**下一次同步开始前**才清理更早版本及失败残留。单份补丁约 2.8 GiB，双版本峰值约 5.6 GiB（低于 R2 免费 10 GB 上限）。旧的 `stella-patch/v1/` 前缀不受本脚本清理范围影响，确认切换完成后可手动删除。

### 从旧版 Worker 代理零停服迁移步骤

1. 先部署最新 `cf-proxy`（已兼容被 Transform Rule 重写后的 `/releases/<id>/patch/...` 路径，并将日志采样率降至 5%）。
2. 在 GitHub 配置 `CF_ZONE_ID` 与 `CF_RULESET_TOKEN`，手动运行一次 **Sync R2 Patches** 完成首份 `releases/<id>/` 上传、校验与 Rewrite Rule 创建。
3. 在 Cloudflare 后台移除 `xtlr.genermanium.top` 的 Worker Custom Domain，改为给 `stellasora-patches` 绑定 R2 Custom Domain `xtlr.genermanium.top`，并添加上述 4 条 Worker Routes 与 2 条 Cache Rules。
4. 验证 `GET https://xtlr.genermanium.top/patch/win/ss_win.mani` 与 `GET https://xtlr.genermanium.top/` 均正常后，可在 R2 后台删除旧的 `stella-patch/v1/` 目录。

## 配置与部署

默认配置在 `wrangler.toml` 中：

- `CNB_BASE_URL`：CNB 站点地址，默认 `https://cnb.cool`
- `CNB_REPO`：仓库路径，默认 `undefined-ux/stellasora-cn-uncensor`
- `CNB_BRANCH`：分支名，默认 `patch`
- `GITHUB_REPO`：GitHub 仓库路径，默认 `undefined-ux/stellasora-cn-uncensor`
- `GITHUB_WORKFLOW`：查询状态的 GitHub Actions 工作流文件名，默认 `build-patch.yml`
- `WINDOWS_HELPER_TAG` / `ANDROID_HELPER_TAG` / `IOS_MITM_TAG`：辅助工具发布 Tag，默认分别为 `windows-helper`、`android-helper`、`ios-mitm`
- `PATCH_CHECK_TOKEN`：自动检查补丁所需的 Worker Secret。使用仅授权目标仓库、具有 Actions 读写权限的 GitHub fine-grained token。在 Cloudflare Worker 的运行时设置中添加加密 Secret，或运行 `npx wrangler secret put PATCH_CHECK_TOKEN`。不要将令牌写入 `wrangler.toml`。
- `GITHUB_TOKEN`（可选，私有仓库或提高 API 限流时通过 `npx wrangler secret put GITHUB_TOKEN` 设置）
- `CNB_TOKEN`（可选，私有仓库时通过 `npx wrangler secret put CNB_TOKEN` 设置）
- `LFS_DIRECT_URL_TEMPLATE`（推荐填写 可选，设置后跳过 Batch API，直接按模板拼接 SHA-256 重定向）

```bash
cd cf-proxy
npm install
npm test
npx wrangler deploy
```

部署完成后，将游戏 `client_config.ini` 中的 `PatchResServerUrl` 设为：

```json
{
  "PatchResServerUrl": "https://<your-worker-subdomain>.workers.dev/patch"
}
```

## 自动检查补丁

Cloudflare Cron 每 5 分钟唤醒一次单例 Durable Object。它只负责初始化或恢复丢失的 Alarm，无需访问代理页面。首次启动后立即检查，已有的定时计划会保留。缺少 `PATCH_CHECK_TOKEN` 时，定时事件会报错，代理仍可使用。配置好 Secret 后下次定时事件会自动启动调度。

Alarm 通过 GitHub `workflow_dispatch` 触发 `master` 上的 `check-patch-updates.yml`，每 2 分钟按运行编号查询结果。检查成功后随机等待 61～95 分钟，给两小时内完成下次检查预留排队和重试时间。请求失败时 5 分钟后重试，已知运行编号时继续查询该次运行。检查失败、取消或记录被删除时，5 分钟后重新触发。平台故障或长时间排队仍可能导致超过两小时。

在 Worker 日志中搜索 `Dispatched patch check` 查看运行编号，搜索 `next check at` 查看下一次计划时间（UTC）。GitHub Actions 中的事件类型为 `workflow_dispatch`，也可以手动运行。已有补丁构建时照常检查版本，并跳过重复构建。
