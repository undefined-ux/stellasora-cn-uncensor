# Stella Sora Patch Cloudflare Worker Proxy

将游戏的 `PatchResServerUrl` 请求代理到 R2 存储桶或 CNB 仓库：

- `/`：HTML 状态页，显示 GitHub Actions 构建状态、各端补丁版本与 CN/INTL 对应版本，并通过平台 Tab 展示对应端使用说明。页面可缓存 30 秒。
- `/badge/<platform>.svg` 与 `/badge/<platform>`：直接输出 SVG 徽章或 Shields.io Endpoint JSON（支持 `win` / `windows`、`and` / `android`、`ios`），显示对应平台适配的 CN / INTL 资源版本。
- `/health`：独立的 JSON 健康检查，不访问 CNB。
- `/patch/<platform>/<filename>` 与 `/r2/patch/<platform>/<filename>`：直接从私有 R2 桶返回清单和资源，支持 `win`、`and`、`ios`、HEAD 和单段 Range 续传。此路径不访问 CNB。
- `/cnb/patch/<platform>/<name>.mani`：直接 `302` 重定向至 CNB Raw 地址。
- `/cnb/patch/<platform>/<name>.unity3d`：从 CNB Raw 读取 Git LFS 指针，默认按 `LFS_DIRECT_URL_TEMPLATE` 拼接下载地址并返回 302。未配置模板时调用 Batch API。

## 开通 R2 镜像

1. 在部署 Worker 的同一 Cloudflare 账户中创建 Standard 存储桶 `stellasora-patches`，使用默认管辖区。保持桶私有，无需启用 r2.dev。部署前先建桶，`wrangler.toml` 已配置 `PATCH_BUCKET` 绑定。
2. 在 [R2 API Tokens](https://developers.cloudflare.com/r2/api/tokens/) 创建 **Object Read & Write** 凭据，范围仅选此桶。把下表中的值放入 GitHub 仓库 **Settings → Secrets and variables → Actions**。先保存两项 Secret，再配置变量启用自动同步。

   | 类型 | 名称 | 内容 |
   | --- | --- | --- |
   | Secret | `R2_ACCESS_KEY_ID` | R2 Access Key ID |
   | Secret | `R2_SECRET_ACCESS_KEY` | R2 Secret Access Key |
   | Variable | `CLOUDFLARE_ACCOUNT_ID` | 32 位 Cloudflare Account ID |

3. 在 GitHub Actions 运行 **Sync R2 Patches**。留空 `release_tag` 选择最新正式补丁，也可指定已发布的 `patch-YYYYMMDDHHMM` 版本。指定旧版本会切换线上 R2 内容，下次自动同步会重新选择最新版本。默认分支的构建成功后自动运行。同步使用内置的只读 `GITHUB_TOKEN`，无须额外的 GitHub PAT、CNB 或 Worker 部署令牌。
4. 按下方步骤部署 Worker。同步工作流只更新桶内容，后续补丁更新无需重新部署。Worker 直接使用桶绑定，无需在 Worker 端保存 S3 密钥。
5. 访问 `/patch/win/ss_win.mani`（或 `/r2/patch/win/ss_win.mani`）检查 HTTP 200 及 `X-Patch-Version`，将客户端配置设为

   ```json
   {
     "PatchResServerUrl": "https://xtlr.genermanium.top/patch"
   }
   ```

   使用自建域名时替换主机名。`/r2/patch` 同样指向 R2；切回 CNB 时把路径改为 `/cnb/patch`。

### 同步、缓存和用量

同步任务校验三个归档的 SHA-256、清单版本及每个资源的 MD5 和大小。相同内容只上传一次。全部上传成功后，单次写入 `stella-patch/v1/current.json` 切换三个平台。同步任务独占 `stella-patch/v1/blobs/`，发布后会清理该目录中不再使用的 64 位小写十六进制哈希对象。不要让其他工具写入同一前缀。上传中断留下的对象会在下次成功同步时复用或清理。

Worker 每次先读取当前索引。完整资源按 SHA-256 在边缘缓存 7 天，清单不缓存。缓存命中仍会消耗 Worker 请求和一次 R2 索引读取，未命中的 GET 还会读取一次文件。新旧版本在同步过程中可能同时占用空间。参见 [R2 计费](https://developers.cloudflare.com/r2/pricing/)。

索引未发布或 R2 不可用时返回 503，文件不在索引中时返回 404。发布切换期间，已取得旧清单的客户端可能需要重启以刷新清单。

## 配置与部署

默认配置在 `wrangler.toml` 中：

- `CNB_BASE_URL`：CNB 站点地址，默认 `https://cnb.cool`
- `CNB_REPO`：仓库路径，默认 `undefined-ux/stellasora-cn-uncensor`
- `CNB_BRANCH`：分支名，默认 `patch`
- `GITHUB_REPO`：GitHub 仓库路径，默认 `undefined-ux/stellasora-cn-uncensor`
- `GITHUB_WORKFLOW`：查询状态的 GitHub Actions 工作流文件名，默认 `build-patch.yml`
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
