# Stella Sora Cloudflare Worker Router (`proxy/cf-worker/`)

**重存储、零 CPU 耗时**设计的 Cloudflare Workers + R2 云端反代路由器：

- **全量预生成存 R2（不存 diff，零运行时 CPU 开销）**：
  - 所有完整反和谐 `.unity3d`（`data/full/*.unity3d`）、预改写并重加密好的 `/meta/and.html`、预改写好的 `ss_and.mani` / `ss_and_add.mani` / `p_*_m.ss_and.mani` 以及轻量索引 `worker-manifest.json` 全部由 GitHub Actions 离线生成并同步至 Cloudflare R2。
  - Worker 运行时**零 AES 加解密、零 Protobuf 编解码、零 MD5 计算、零清单改写、零差分合成**，单次请求 CPU 耗时 `< 1 ms`，完美适配 Cloudflare Workers 免费版 `10 ms` CPU 限制与 R2 免费 `10 GB` 存储 + 零出站流量费。
- **路由行为**：
  - `/meta/{and,win,ios}.html` → 直接流式返回 R2 预加密索引
  - `ss_*.mani` / `p_*_m.*` → 直接流式返回 R2 预改写清单
  - 已反和谐资源（含 `p_k_n.<name>`）→ 直接流式返回 R2 完整 `.unity3d`（支持 `Range` / `206` / `HEAD` / `ETag`）
  - 未修改官服资源 → 直接返回 `302` 跳转至国服官服 CDN（零 Worker 流量消耗，也可改 `PASSTHROUGH_MODE=proxy` 透传）
  - 辅助端点：`/health`、`/_router/status`、`/_router/releases/latest`、`/_router/download/<tag>/<asset>`

## 部署前需要补充的配置 / Secrets

1. 创建 R2 存储桶：
   ```bash
   cd proxy/cf-worker
   npm install
   npx wrangler r2 bucket create stellasora-patches
   ```
2. 在 GitHub 仓库 `Settings -> Secrets and variables -> Actions` 配置：
   - `CF_ACCOUNT_ID`：Cloudflare Account ID
   - `CLOUDFLARE_API_TOKEN`：具有 `Workers Scripts: Edit` 权限的 API Token
   - `CF_R2_BUCKET`：R2 桶名（默认 `stellasora-patches`）
   - `CF_R2_ACCESS_KEY_ID` / `CF_R2_SECRET_ACCESS_KEY`：R2 S3 API 密钥（用于 GitHub Actions 自动同步预生成产物）
3. 可选自定义域名：在 `wrangler.toml` 取消注释 `routes` 并填入托管在 Cloudflare 的域名。

## 本地测试

```bash
cd proxy/cf-worker
npm test
```
