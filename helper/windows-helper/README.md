# 星塔补丁助手 · Windows

基于 Rust、GPUI 和 GPUI Component 的国服 Windows 客户端补丁工具。

## 使用

1. 用官方启动器完成游戏资源更新，完全退出游戏。
2. 双击 `stella-helper.exe`。非管理员进程会通过 Windows 的 `runas` 请求 UAC 授权。拒绝授权会退出，已提升权限时不会重复请求。
3. 核对游戏目录。找到多个 `xtlr.exe` 时，点击目标路径旁的「选择此目录」。如果路径不对，可用「手动选择」指定包含 `xtlr.exe` 的文件夹。
4. 助手自动检查版本。点击「下载并安装」开始操作。资源总量包含已在本机的文件，校验通过的文件不会重新下载。下载可以暂停，再次安装时复用已完成的文件。写入期间请勿启动游戏。
5. 显示安装完成后，用官方启动器进入游戏。下次可用「检查更新」检查新版本，或用「校验并修复」补齐损坏的资源。

## 查找范围

依次检查所有已挂载盘符的 `X:\YostarGames\StellaSora_CN\xtlr.exe`。如果没有命中，助手会通过本机 IPC 查询已运行的 Everything。若 Everything 不可用、超时或无有效结果，就并行遍历本机固定盘、可移动盘及 RAM 盘。无需安装 Everything。

每一步都会收集该步骤的全部结果。有结果时结束搜索。全盘遍历跳过无法访问的目录和重解析点，避免目录联接循环，不递归扫描网络共享。搜索可以停止，然后手动选择目录。

## 下载与写入

「下载并发数」默认为 4，可用滑块或加减按钮在 1～32 之间调整。设置自动保存到 `%LOCALAPPDATA%\StellaHelper\settings.json`，下次启动时读取。下载过程中也可调整，降低上限时正在传输的文件会继续完成，等活动任务数低于新上限再开始下一个文件。

从 [CNB patch 分支](https://cnb.cool/undefined-ux/stellasora-cn-uncensor/-/tree/patch) 读取 `versions.json` 和 `win/ss_win.mani`，对照游戏目录下 `Persistent_Store\ss_win.mani` 的国服资源版本及客户端版本。当待下载资源的体积超过补丁全量总大小的 50% 时，直接从 CNB Release 流式下载并解压单文件全量包 `patch-windows.tar.gz`（校验 `.sha256` 与包内每个文件的大小及 MD5，已校验文件即时写入缓存，暂停或中断后继续下载可复用已提取文件；若全量包暂不可用则自动回退到逐文件下载）。未超过 50% 时按逐文件模式优先处理大文件，合并 Git LFS 下载地址请求。遇到 HTTP 429 时暂停新请求、按退避时间等待并临时降低本次下载的并发上限，不修改用户设置。普通错误最多重试 3 次。每个文件都校验大小与 MD5，LFS 对象额外校验 SHA-256。

助手只在用户选择安装后写入游戏目录。资源放入 `Patch_Store\AssetBundles\`，以反斜杠路径合并 `file_versions.dat`。在 `client_config.ini` 的 JSON 对象中设置 `PatchResServerUrl` 为 `https://xtlr.genermanium.top/patch`，保留其他字段。原配置格式无效时停止写入。

游戏目录中只写入补丁资源与游戏配置，不保留助手自己的文件。安装记录、目录锁、下载缓存和还原备份按游戏目录的规范化路径哈希隔离保存在 `%LOCALAPPDATA%\StellaHelper\games\<目录哈希>\` 下（`cache\` 存放下载缓存，`backups\` 存放还原所需备份）。首次安装建议预留资源总量两倍的空间，替换旧资源还需备份空间。暂停或下载失败时保留已校验的完整缓存文件，安装或移除完成后自动清理不再需要的缓存与多余备份，仅保留移除补丁仍需的原始资源备份。若强制退出留下了未下载完成的临时文件，下次打开同一游戏目录取得目录锁后会自动清理。打开曾由旧版助手操作过的游戏目录时，助手会先校验并迁移旧版 `.stella-helper\` 中的记录与备份，再自动清理旧目录；若发现新旧记录冲突或无法识别的文件，则停止迁移并保留原件。

- 「移除补丁」还原助手改动前的资源、对应版本记录和服务器字段。安装前已有的补丁会保留。移除时跳过内容或版本记录被外部替换的资源。
- 写入失败会尝试回滚。如果意外退出，重新打开助手并选择同一目录，退出游戏后点击「恢复上次写入」。发现外部修改时停止恢复并保留备份。移除或恢复前请勿删除 `%LOCALAPPDATA%\StellaHelper\`。

## 构建与测试

在 Windows x64 上安装 Rust stable MSVC、Visual Studio 的「使用 C++ 的桌面开发」工作负载和 Windows SDK。在本目录执行以下命令。

```powershell
cargo fmt --check
cargo clippy --locked --release --all-targets -- -D warnings
cargo test --locked --release
cargo build --locked --release
```

默认产物为 `target\release\stella-helper.exe`。提交源码时保留 `Cargo.lock`，忽略 `target\`。使用测试时请先退出游戏，测试会检测 `xtlr.exe` 进程。默认测试使用临时目录，无需联网访问 CNB。

可选的联网测试会下载清单中最小的一个 Windows 资源，在临时目录验证安装与移除。

```powershell
cargo test --locked --release live_cnb -- --ignored --nocapture
```

如需测量并发下载耗时，运行 `cargo test --locked --release live_speed -- --ignored --nocapture`。它会下载最小的 12 个资源到临时目录，并逐一校验。
