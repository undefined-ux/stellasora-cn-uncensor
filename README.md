# Stella Sora CN Uncensor (`stellasora-cn-uncensor`)

面向《星塔旅人》（Stella Sora）国服的 **Android 本地反向代理客户端** 与 **自动化反和谐资源构建/发布管线**。

## 仓库结构

```text
.
├── app/                                # Android 本地反代客户端 (Kotlin / Jetpack Compose / OkHttp / Shizuku)
├── builder/                            # Python 资源构建与校验层 (stella-builder)
├── worker/                             # Cloudflare Worker + R2 云端反代路由器
└── .github/workflows/
    ├── update-android-patches.yml      # 定时检查 CDN 更新 -> 发布 patch-and-* Release -> 同步 R2 -> 触发 app-* APK 发布
    ├── build-android-apk.yml           # Android APK 打包与 app-* Release 发布（支持 tag/手动/联动调用）
    ├── deploy-worker.yml               # Cloudflare Worker 测试与自动部署
    └── builder-ci.yml                  # builder 单元测试 CI
```

## 核心特性

- **双构建产物（Android 端 Diff 与完整 Patch 分离发布）**：
  - **Android Diff 差分包（`proxy-delta` 模式，约 29 MiB）**：包含 `routes.db` + 紧凑型 `SSPATCH1` 差分文件（`deltas/*.sspatch`）。可直连复用的资源记录为国际服 CDN `alias`，需原位纹理替换或 Live2D `/noncen/ -> /cen/` 改写的资源在端侧按需合成并校验。
  - **Android 完整 Patch 包（`full-pack` 模式）**：包含 `routes.db`（全量 `action=local` 路由）+ 全部完整反和谐 `.unity3d` 文件（`data/full/*.unity3d`）以及 `manifest.tsv`、`restore-profile.json`、`game_version.txt`。既可直接放入 Android 反代客户端作为 100% 本地离线覆盖层，也可作为离线完整补丁包使用。
  - **独立路由库**：每次 Release 同步提供独立的 `routes-android-diff.db` 与 `routes-android-full.db` 以及 `SHA256SUMS.txt`、`release-meta.json`。
- **定期自动检测与零冗余构建**：
  - GitHub Actions 每 6 小时自动拉取国服（`nova-static.yostar.cn`）与国际服（`nova-static.stargazer-games.com`）Android 加密索引 `/meta/and.html` 及完整补丁清单链，并与最新 Release 的 `release-meta.json` 比对 `GAME_VER`、`RES_VER`、补丁数及候选资源指纹（`candidates_sha256`）。
  - 仅在检测到版本或资源差异变化（或手动触发 `force_rebuild`）时才执行完整下载、合成、严格校验（MD5 / SHA-256 / Unity AssetBundle CRC32 / 1-bit 越界篡改反向自测）并发布新 Release。

## GitHub Release 产物与 Tag 规范

仓库将 **资源补丁** 与 **Android 客户端 APK** 分离为两套独立的 Release Tag：

- **资源补丁 Release**：标签 `patch-and-v<GAME_VER>-cn<CN_RES_VER>-intl<INTL_RES_VER>`
- **Android APK Release**：标签 `app-v<APP_VER>-cn<CN_RES_VER>`（或手动推送 `app-v<APP_VER>` 标签触发）

补丁 Release 包含以下文件：

| 文件 | 说明 |
| :--- | :--- |
| `stellasora-android-diff-v*.zip` | Android 端差分包：`routes.db` + `deltas/*.sspatch` + `proxy-routes.json` + `build-report.json` |
| `stellasora-android-full-v*.zip` | Android 端完整 Patch 包：`routes.db` + `data/full/*.unity3d` + `data/manifest.tsv` + `data/restore-profile.json` + `data/game_version.txt` |
| `routes-android-diff.db` | Android Diff 模式独立 SQLite 路由数据库 |
| `routes-android-full.db` | Android 完整包模式独立 SQLite 路由数据库 |
| `release-meta.json` | 本次构建的版本信息、候选指纹与产物元信息 |
| `SHA256SUMS.txt` | 所有 Release 产物的 SHA-256 校验和 |

## 本地开发与构建

### 1. 构建补丁与 `routes.db`（`builder/`）

```bash
cd builder
uv sync

# 检查国服/国际服 Android CDN 差异
uv run stella-builder check-update --platform and

# 构建 Android Diff 差分包 (routes.db + deltas/*.sspatch)
uv run stella-builder build --platform and --mode proxy-delta --out-dir out/android-diff --workers 4
uv run stella-builder verify out/android-diff

# 构建 Android 完整 Patch 包 (routes.db + data/full/*.unity3d)
uv run stella-builder build --platform and --mode full-pack --out-dir out/android-full --workers 4
uv run stella-builder verify out/android-full

# 打包为 Release 产物结构
uv run stella-builder package-release \
  --diff-dir out/android-diff \
  --full-dir out/android-full \
  --out-dir out/release
```

更多命令与表结构说明请参见 [builder/README.md](builder/README.md)。

### 2. 构建 Android 反代客户端（`app/`）

1. 从 [GitHub Releases](https://github.com/undefined-ux/stellasora-cn-uncensor/releases) 下载最新的 `stellasora-android-diff-*.zip`（或本地构建 `out/android-diff`），将其中的 `routes.db` 与 `deltas/` 解压至 `app/src/main/assets/proxy/`。
2. 使用 Android Studio 或 Gradle 构建：

```bash
./gradlew assembleRelease
```

> 说明：`app/src/main/assets/proxy/` 中的二进制补丁与 `routes.db` 由 GitHub Actions 自动构建并发布至 Release，不纳入 Git 源码版本追踪。

## License

本项目采用 [MIT License](LICENSE)。
