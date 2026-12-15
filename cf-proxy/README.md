# Stella Sora Patch Cloudflare Worker Proxy

将游戏的 `PatchResServerUrl` 请求代理到 CNB 仓库：

- `/`：HTML 状态页，显示 GitHub Actions 构建状态、各端补丁版本与 CN/INTL 对应版本，并通过平台 Tab 展示对应端使用说明。页面可缓存 30 秒。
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
