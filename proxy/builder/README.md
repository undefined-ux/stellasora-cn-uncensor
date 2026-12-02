# Stella Sora Uncensor Build Layer (`stella-builder`)

面向 **Reverse Proxy 架构**、从 CDN 加密文件列表（`/meta/{win,and,ios}.html`）出发的完整自动化构建层，复现 [`xtlr-uncensor`](https://github.com/stephen0128123-coder/xtlr-uncensor) 的检测标准、增量补丁还原、纹理原位重拼、Live2D 路径改写与严格校验。

## 核心设计（Reverse Proxy + SQLite 路由库）

- **可直接复用国际服原包的资源（`action = "alias"`）**：**不做本地落盘**，仅在 `routes.db` 中记录 `request_path` / `cn_request_path` → 国际服 CDN 直链 `proxy_target` 及清单元数据（`md5` / `size` / `crc`），由反代直接转发至国际服 CDN。
- **必须修改/合成的资源（`action = "local"`）**：包括 `icon-*`（保留国服 `path_id` 逐纹理替换）、Live2D（`/noncen/` → `/cen/` 改写）、抽卡封面/PS 剧情补丁，以及国际服端本身依赖 BSDIFF40 增量补丁而无单文件直链的资源。构建层合成并严格校验后写入 `overlays/`，同时计算游戏引擎认可的精确 **Unity AssetBundle CRC32**（全部解压节点拼接字节的 IEEE CRC32）写入 `routes.db`（并附带 `recipe_json` 配方，反代层既可直接下发本地 overlay，也可按配方扩展实时改写）。
- **无差异 / 官方已补齐 / 规格不兼容延后资源**：自动跳过（透传国服 CDN），并在 `build-report.json` 中如实披露例外。

## SQLite 表结构（`routes.db`）

- `meta(key, value)`：记录平台、国服/国际服版本号、`mode` 与构建时间。
- `routes`：
  - `filename`（PK）、`platform`、`family`、`layer`（`IR` / `PS`）
  - `action`（`alias` / `local`）、`strategy`（`reuse_foreign` / `patch_textures` / `rewrite_l2d_cen`）
  - `request_path`（逻辑路径 `/res/{plat}/{filename}`，已建索引）
  - `cn_request_path`（国服版本化路径 `/res/{plat}/{cn_folder}/{cn_cdn_file}`，已建索引）
  - `proxy_target`（`alias` 时为国际服 CDN 完整 URL；`local` 时为 `overlays/{filename}`）
  - `cn_upstream_url`、`foreign_upstream_url`
  - `official_md5` / `official_size` / `official_crc`
  - `target_md5` / `target_sha256` / `target_size` / `target_crc`（可直接用于反代改写 `ss_{plat}.mani`）
  - `recipe_json`、`exceptions_json`

## 常用命令

```bash
cd builder

# 1. 从 CDN 文件列表扫描差异候选（支持 win / and / ios）
uv run stella-builder scan --platform win --out-json out/scan-win.json

# 2. 默认 proxy 模式：alias 仅入库不落盘，仅对需改写资源生成 overlays/ + routes.db
uv run stella-builder build --platform win --out-dir out/proxy-win --workers 4
uv run stella-builder build --platform and --out-dir out/proxy-and --workers 4

# 3. 子集快速验证（含 1-bit 越界篡改反向测试与可选预览图导出）
uv run stella-builder build --platform win --out-dir out/sample \
  --only icon-0.unity3d char_l2d_10801.unity3d char_2d_10801.unity3d \
         char_avg_2d_avg3_173.unity3d char_avg_2d_avg1_139.unity3d \
         ui_gachacover_cover_20161.unity3d ui_gachacover_cover_20139.unity3d \
         npc_l2d_917302.unity3d \
  --negative-test all

# 4. 查询 routes.db 路由表
uv run stella-builder lookup out/sample/routes.db
uv run stella-builder lookup out/sample/routes.db --path /res/win/char_2d_10801.unity3d

# 5. 独立回读校验（DB 一致性 + overlay MD5/SHA256/Unity CRC32 + alias 无本地残留）
uv run stella-builder verify out/sample

# 6. 传统确定性发现漏斗：自动探测 9 大包族之外的未知差异 .unity3d（输出反向依赖图 + 三联 Diff 热力图）
uv run stella-builder discover --platform and --out-dir out/discover-and --workers 4
uv run stella-builder discover --platform win --out-dir out/discover-win --workers 4

# 7. 如需兼容 xtlr-uncensor 离线全量包结构（data/full + manifest.tsv + restore-profile.json + routes.db）
uv run stella-builder build --platform and --mode full-pack --out-dir out/full-and --workers 4

# 8. 轻量差分模式（alias + SSPATCH1 deltas + routes.db，适合 Android 端 diff 发布）
uv run stella-builder build --platform and --mode proxy-delta --out-dir out/diff-and --workers 4

# 9. 自动检测 CDN 更新、打包 GitHub Release 产物与导出 CF Worker R2 预生成包
uv run stella-builder check-update --platform and --prev-meta prev-release-meta.json --out-json out/update-check.json
uv run stella-builder package-release --diff-dir out/diff-and --full-dir out/full-and --out-dir out/release
uv run stella-builder export-worker --full-dir out/full-and --out-dir out/r2-site
```
