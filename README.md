# Stella Sora CN Uncensor

面向《星塔旅人》（Stella Sora）国服的自动化反和谐资源

[![Deploy to Cloudflare](https://deploy.workers.cloudflare.com/button)](https://deploy.workers.cloudflare.com/?url=https://github.com/undefined-ux/stellasora-cn-uncensor/tree/master/proxy/cf-worker)


> [!NOTE]
> 工具为在Openai和Google星塔许愿出的神器 对边缘情况考虑可能不足
>
> 考虑到CloudFlare Free Tier的限制 可能存在超出免费额度导致的服务不可用 推荐自行部署或等待额度恢复

## Usage

CF Worker
> [!TIP]
> 由于未配置自定义域名 故可能存在CF Worker在部分区域被阻断现象 需自行处理

Android 官服需要在本地`/sdcard/Android/data/com.RoamingStar.StellaSora/files/client_config_local.ini` 写入 `{"LocalResServerUrl":"https://stellasora-cn-uncensor-router.undefined-1.workers.dev"}`
  
App 
> [!WARNING]
> 需要保证网络环境可访问[悠星台服CDN](nova-static.stargazer-games.com)

安装app后， 使用[Shizuku](https://github.com/rikkaapps/shizuku)/Root授权后自动写入配置文件, 或使用文件管理器打开`/sdcard/Android/data/com.RoamingStar.StellaSora/files/client_config_local.ini` 写入 `{"LocalResServerUrl":"http://127.0.0.1:5123"}`


## 仓库结构

```text
.
├── android/                            # Android 本地反代客户端（独立完整 Gradle 工程）
│   ├── app/
│   ├── gradle/
│   ├── build.gradle.kts
│   ├── settings.gradle.kts
│   └── gradlew
├── proxy/
│   ├── builder/                        # Python 补丁构建、校验与 R2 预生成工具 (stella-builder)
│   └── cf-worker/                      # Cloudflare Worker + R2 零 CPU 耗时云端反代路由器
└── .github/workflows/
    ├── update-android-patches.yml      # 定时检查 CDN 更新 -> patch-and-* Release -> 同步 R2 -> 联动 app-* APK 发布
    ├── build-android-apk.yml           # Android APK 独立构建与 app-* Release 发布
    ├── deploy-worker.yml               # Cloudflare Worker 单元测试、类型检查与自动部署
    └── builder-ci.yml                  # proxy/builder 单元测试 CI
```

## 核心特性

- **Android 端 Diff 与完整 Patch 分离发布**：
  - **Android Diff 差分包（`proxy-delta` 模式，约 29 MiB）**：`routes.db` + 紧凑型 `SSPATCH1` 差分（`deltas/*.sspatch`），专供内置进 Android 客户端 APK 或轻量更新。
  - **Android 完整 Patch 包（`full-pack` 模式）**：`routes.db`（全量 `action=local`）+ 全部完整反和谐 `.unity3d`（`data/full/*.unity3d`）+ `manifest.tsv` + `restore-profile.json`。
  - **独立 `routes.db`**：每次补丁 Release 同步提供 `routes-android-diff.db` 与 `routes-android-full.db`。
- **Cloudflare Worker + R2「重存储、零 CPU」云端路由**：
  - GitHub Actions 离线调用 `stella-builder export-worker`，直接将 **全部完整 `.unity3d` 补丁（不存 diff）**、预改写加密好的 `/meta/and.html`、预改写好的 `ss_and.mani` / `ss_and_add.mani` / `p_*_m.ss_and.mani` 与轻量索引 `worker-manifest.json` 同步到 Cloudflare R2。
  - Worker 运行时不做任何加解密、清单解析或差分合成，单次请求 CPU `< 1 ms`，适配 Cloudflare 免费额度（Workers 10 ms CPU / R2 10 GB 存储零流量费）。
- **APK 与资源补丁分 Tag 独立发布**：
  - 资源补丁 Release：`patch-and-v<GAME_VER>-cn<CN_RES_VER>-intl<INTL_RES_VER>`
  - Android 客户端 Release：`app-v<APP_VER>-cn<CN_RES_VER>`（或推送 `app-v<APP_VER>` 标签触发）

## 本地开发与构建

### 1. 构建补丁与 R2 预生成站点（`proxy/builder/`）

```bash
cd proxy/builder
uv sync

# 检查国服/国际服 Android CDN 差异
uv run stella-builder check-update --platform and

# 构建 Android Diff 差分包 (routes.db + deltas/*.sspatch)
uv run stella-builder build --platform and --mode proxy-delta --out-dir out/android-diff --workers 4
uv run stella-builder verify out/android-diff

# 构建 Android 完整 Patch 包 (routes.db + data/full/*.unity3d)
uv run stella-builder build --platform and --mode full-pack --out-dir out/android-full --workers 4
uv run stella-builder verify out/android-full

# 导出零 CPU 耗时 CF Worker R2 静态包 (meta/ + manifests/ + data/full/ + worker-manifest.json)
uv run stella-builder export-worker --full-dir out/android-full --out-dir out/r2-site
```

更多命令参见 [proxy/builder/README.md](proxy/builder/README.md)。

### 2. Cloudflare Worker 路由器（`proxy/cf-worker/`）

```bash
cd proxy/cf-worker
npm test
```

部署与 Secrets 说明参见 [proxy/cf-worker/README.md](proxy/cf-worker/README.md)。

### 3. 构建 Android 客户端（`android/`）

1. 下载最新 `stellasora-android-diff-*.zip`（或本地构建 `out/android-diff`），将 `routes.db` 与 `deltas/` 解压至 `android/app/src/main/assets/proxy/`。
2. 在 `android/` 目录下执行构建：

```bash
cd android
./gradlew assembleRelease
```

## License

本项目采用 [MIT License](LICENSE)。
