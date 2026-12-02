# Stella Sora Cloudflare Worker Router (`proxy/cf-worker/`)

**重存储、零 CPU 耗时**设计的 Cloudflare Workers 云端反代路由器（已部署至 `https://stellasora-cn-uncensor-router.undefined-1.workers.dev`）：

- **全量预生成（只存 Full Patch，不存 Diff，零运行时 CPU 开销）**：
  - 所有完整反和谐 `.unity3d`、预改写并重加密好的 `/meta/and.html`、预改写好的 `ss_and.mani` / `ss_and_add.mani` / `p_*_m.ss_and.mani` 以及轻量索引 `worker-manifest.json` 全部由 GitHub Actions 离线生成并推送至滚动 Release `worker-and-latest`（零信用卡、无限免费存储，Cloudflare 边缘自动缓存；如果未来启用 R2 并绑定 `PATCH_BUCKET`，Worker 会自动优先读取 R2）。
  - Worker 运行时**零 AES 加解密、零 Protobuf 编解码、零 MD5 计算、零清单改写、零差分合成**，单次请求 CPU 耗时 `< 1 ms`，完美适配 Cloudflare Workers 免费版 `10 ms` CPU 限制。
- **路由行为**：
  - `/health` 或 `/_router/status` → 查看当前加载版本、存储源及路由统计
  - `/meta/{and,win,ios}.html` → 直接流式返回预加密索引
  - `ss_*.mani` / `p_*_m.*` → 直接流式返回预改写清单
  - 已反和谐资源（含 `p_k_n.<name>`）→ 直接流式返回完整 `.unity3d`（支持 `Range` / `206` / `HEAD` / `ETag`）
  - 未修改官服资源 → 直接返回 `302` 跳转至国服官服 CDN（零 Worker 流量消耗）
  - 辅助端点：`/_router/releases/latest`、`/_router/download/<tag>/<asset>`

## 自动部署配置（可选）

- Worker 已通过 Cloudflare MCP 直接部署上线（Account ID `fb348df59895164d324d05ae794ac569`）。
- 如需以后修改 `proxy/cf-worker/` 后由 GitHub Actions 自动重新部署，在 GitHub 仓库 Secrets 添加：
  - `CF_ACCOUNT_ID`：`fb348df59895164d324d05ae794ac569`
  - `CLOUDFLARE_API_TOKEN`：具有 `Workers Scripts: Edit` 权限的 API Token
- 如需自定义域名（推荐国内直连），将域名托管到 Cloudflare 后在 `wrangler.toml` 取消注释 `routes` 即可。

## 本地测试

```bash
cd proxy/cf-worker
npm test
```
