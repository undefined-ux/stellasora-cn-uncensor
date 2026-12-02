# Stella Sora Cloudflare Worker Router (`worker/`)

基于 Cloudflare Workers + Cloudflare R2 的云端反代路由器，完整复用与 Android 本地反代（`AndroidResourceRouter.kt`）一致的协议改写逻辑：

- **自动改写加密索引 `/meta/{and,win,ios}.html`**：使用 Web Crypto AES-128-CBC 解密国服索引，更新改写后清单与路由资源的 MD5，重新加密返回。
- **自动改写资源清单 `ss_and.mani` / `ss_and_add.mani` / `p_*_m.ss_and.mani`**：同步更新 MD5 / Size / CRC32，剔除已被替换资源的国服 `U` 增量补丁指令并重算 `$BIN_DIFF_PATCH_INFO`。
- **R2 边缘直出完整覆写包**：从 R2 Bucket (`PATCH_BUCKET`) 流式返回改写后的 `.unity3d`（支持 HTTP `Range` / `206` / `HEAD` / `ETag`，R2 免费额度 10 GB 存储 + 零流量费）。
- **国际服 `alias` 转发与国服透传**：未修改资源默认 302 跳转回官服 CDN（零 Worker 带宽占用），版本不匹配时自动回退国服防止客户端校验失败。
- **辅助端点**：
  - `GET /health` 或 `GET /_router/status`：查看当前路由库版本与 R2 绑定状态。
  - `GET /_router/releases/latest`：查询最新 `patch-and-*` 与 `app-*` GitHub Release。
  - `GET /_router/download/<tag>/<asset>`：通过 Cloudflare 边缘代理下载 Release 产物。

## 部署准备（需要补充的配置 / Secrets）

1. **创建 R2 存储桶**：
   ```bash
   cd worker
   npm install
   npx wrangler r2 bucket create stellasora-patches
   ```
2. **在 GitHub 仓库 `Settings -> Secrets and variables -> Actions` 中配置**：
   - `CLOUDFLARE_API_TOKEN`：具有 **Workers Scripts: Edit** 权限的 API Token（用于自动部署 Worker）。
   - `CF_ACCOUNT_ID`：你的 Cloudflare Account ID（Worker 部署与 R2 同步共用）。
   - `CF_R2_ACCESS_KEY_ID` / `CF_R2_SECRET_ACCESS_KEY`：R2 S3 API Token（具有该 Bucket 读写权限，用于 GitHub Actions 自动同步 `proxy-routes.json` 与 `data/full/*.unity3d`）。
   - `CF_R2_BUCKET`：R2 桶名（默认 `stellasora-patches`，需与 `wrangler.toml` 一致）。
3. **可选自定义域名**：在 `worker/wrangler.toml` 中取消注释 `routes` 并填入你托管在 Cloudflare 的域名（国内访问推荐绑定自定义域名，避免 `*.workers.dev` 被阻断）。

## 本地测试

```bash
cd worker
npm test
```
