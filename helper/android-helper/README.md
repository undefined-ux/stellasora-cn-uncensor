# 星塔补丁助手

独立 Gradle 工程，包名 `top.undefinedux.stella`，仅构建 Android。界面位于 `:ui` 的 KMP commonMain，使用 Compose Multiplatform 和 Miuix。下载、持久化、Root 和 Shizuku UserService 位于 `:app`。

## 使用

1. 先启动国服并完成官方资源下载，再彻底退出游戏。当前仅处理主用户的 `/storage/emulated/0/Android/data/com.RoamingStar.StellaSora/files/`。
2. 点「检查更新」，确认国服资源版本、客户端版本和下载量。点「下载补丁」，保持应用在前台。可以暂停，重新打开后继续。下载和校验无需 Root 或 Shizuku。
3. 选 Shizuku 并启动服务、授权，或选 Root 并在写入时授予超级用户权限。点「安装补丁」。写入期间不要启动游戏。新设备首次安装建议至少留出补丁体积两倍的空间，覆盖旧版本还需要临时备份空间。
4. 显示安装完成后即可关闭助手并启动游戏。想更新时再点「检查更新」。缓存齐全时可以离线安装。
5. 「移除补丁」只处理本应用记录且内容未被替换的资源和相应版本记录。会恢复之前的自定义服务器字段或移除助手设置的字段。安装时已存在的同名资源也会纳入管理，移除不会找回被覆盖的旧资源。卸载助手或清除其数据会丢失记录和缓存，请先移除补丁。

## 下载与校验

直接读取 [CNB patch 分支](https://cnb.cool/undefined-ux/stellasora-cn-uncensor/-/tree/patch) 的 `versions.json`、`android/ss_and.mani` 和 `android/<name>.unity3d`。当缺失资源体积超过补丁全量总大小的 50% 时，直接从 CNB Release 流式下载并解压单文件全量包 `patch-android.tar.gz`（校验 `.sha256` 及每个文件的大小与 MD5，已提取文件即时落盘缓存；全量包不可用时自动回退至逐文件模式）。未超过 50% 时按逐文件模式识别 Git LFS 指针并调用仓库的 `.git/info/lfs/objects/batch` 下载。下载不经过 Worker，也不需要在应用里配置令牌。

最多 4 个文件并发下载，相同 MD5 的文件只请求一次。普通下载错误和校验失败共享首次请求后的 3 次重试。遇到 HTTP 429 时暂停所有任务的新请求。每个文件独立按 2、4、8 秒指数退避，指数部分上限 120 秒。收到 Retry-After 时取两者较大值，支持秒数和 HTTP 日期。持续限流会一直等待，可以暂停下载。暂停在当前网络请求返回或超时后生效。

应用私有 files 目录保存清单、以 MD5 命名的完整资源以及安装后合并的 `client_config.ini` 副本。校验大小、MD5，LFS 另验 SHA-256。未完成文件不会作为缓存发布。续传粒度为单个文件。全部下载成功后清理不再引用的旧资源缓存；写入游戏并校验完成后自动清理已下载的资源缓存、临时文件与应用 `cacheDir`（保留 `installed.json`、`manifest.json` 和 `client_config.ini` 用于移除补丁与状态展示）。

## 游戏写入与恢复

按参考 APK 1.3.0 的格式核对 `Persistent_Store/ss_and.mani` 前两行，把资源写入 `Patch_Store/AssetBundles/`，更新 `file_versions.dat` 的对应路径与 MD5。配置文件是 JSON，写入前读取游戏当前配置，合并 `PatchResServerUrl`，其余字段按 JSON 保留，排版可能变化。游戏自己的补丁地址沿用仓库默认值 `https://xtlr.genermanium.top/patch`。CNB raw 会返回 LFS 指针，不能直接作为游戏的补丁服务器。

写入前备份有变化的文件，写入后逐一复核。若中途异常会尝试回滚。进程中断后重新打开助手，退出游戏并点「恢复上次未完成的写入」。恢复时如发现文件已被第三方改动，会停下并保留备份。不要清除应用数据。

## 构建和测试

使用 JDK 25、Android SDK Platform 37.0、Build Tools 37.0.0。在本目录执行

```powershell
.\gradlew.bat :app:testDebugUnitTest :app:lintDebug :app:assembleDebug
```

默认产物为 `app/build/outputs/apk/debug/app-debug.apk`。调试构建用于本地验证。离线测试使用 MockWebServer 和模拟游戏目录，无需设备或在线仓库。真机验收时分别用 Shizuku 和 Root 检查游戏启动、重复安装和移除。部分系统可能限制 shell 访问 Android/data，授权成功后仍需确认写入结果。
