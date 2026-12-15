# Stella Sora Patch Cloudflare Worker Proxy

将游戏的 `PatchResServerUrl` 请求代理到 CNB 仓库：

- `/`：HTML 状态页，显示 GitHub Actions 构建状态、各端补丁版本与 CN/INTL 对应版本，并通过平台 Tab 展示对应端使用说明。页面可缓存 30 秒。
- `/badge/<platform>.svg` 与 `/badge/<platform>`：直接输出 SVG 徽章或 Shields.io Endpoint JSON（支持 `win` / `windows`、`and` / `android`、`ios`），显示对应平台适配的 CN / INTL 资源版本。
- `/health`：独立的 JSON 健康检查，不访问 CNB。
- `/patch/<platform>/<name>.mani`：直接 `302` 重定向至 CNB Raw 地址。
- `/patch/<platform>/<name>.unity3d`：拉取 CNB Raw 获取 Git LFS 指针并解析 `sha256` 与 `size`，调用 CNB Git LFS Batch API 获取真实下载直链后 `302` 重定向（支持通过 Cloudflare Edge Cache 缓存指针与签名直链）。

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
