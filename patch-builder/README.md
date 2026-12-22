# Stella Sora Builder

## 独立补丁服务器

Builder 只生成 `PatchResServerUrl` 使用的完整 AssetBundle 和清单。在 `patch-builder` 目录下执行以下命令。构建需要 Python 3.11+、uv 和可访问国服、国际服 CDN 的网络。

```powershell
uv sync --frozen
uv run stella-builder build --patch-version 1
uv run stella-builder verify
```

省略 `--platform` 时依次构建 Windows、Android 和 iOS。三个平台使用同一补丁版本，分别读取自己的国服客户端版本、资源、Tag 和依赖。每个平台内默认用 4 个线程。全部验证通过后发布，资源先于清单落盘。构建或校验失败会保留上一版。发布时请暂停静态服务，避免正在下载的客户端读到混合版本。

```text
out/site/
├── client_config.ini.example
└── patch/
    ├── win/
    │   ├── ss_win.mani
    │   └── *.unity3d
    ├── and/
    │   ├── ss_and.mani
    │   └── *.unity3d
    └── ios/
        ├── ss_ios.mani
        └── *.unity3d
```

### Rust 差分合并和像素统计

CNB 仅在有待更新平台时构建 `native/` 下的 PyO3 模块。同步任务在三个平台间共享一个 Rayon 线程池，大小取自 `--workers`。日志中的 `BSDIFF backend` 标记实际后端。缺少模块时本地使用 Python 实现，原生合并失败会直接报错。

本地安装 Rust 1.88 或更高版本后，在 `patch-builder` 目录执行：

```bash
uv sync --frozen
uv pip install --no-deps ./native
uv run --no-sync python -c "import stella_bsmerge; print(stella_bsmerge.rgba_diff_stats.__text_signature__)"
uv run --no-sync pytest -q
```

再次执行精确同步 `uv sync` 可能移除单独安装的扩展。需要时重新执行安装命令。也可用 `uv build --wheel --out-dir out/wheels ./native` 为当前平台打包。

```python
from stella_bsmerge import merge, Merger

# path: Vec<String>，首项是基础文件，随后是有序的 BSDIFF40 文件。
paths = ["base.bin", "p1.bsdiff", "p2.bsdiff"]
data = merge(path=paths, threads=4)  # 返回 bytes，不覆盖原文件

# 多次调用时复用线程池。可选 checksums 每项为应用对应补丁后的目标 MD5。
pool = Merger(4)
data = pool.merge(paths)

# 0.2.0 起，一次提交多条独立的差分链。
cn, intl = pool.merge_many([paths, ["intl.bin", "intl.bsdiff"]])
```

Rayon 自行调度各条链，返回的 `list[bytes]` 保持输入顺序。合并错误中的 `job` 从 0 开始编号。可选的 `checksums` 是与各条链对应的二维列表，每个补丁对应一个目标 MD5。

构建器每批最多提交 8 对国服和国际服资源，按还原后合计 96 MiB 分批，超出目标的单对资源独立处理。Unity 处理当前批时，后台预取下一批。已还原的缓存和批内重复内容不会重复合并。日志中的 `native_batches` 和 `native_chains` 分别统计实际调用次数和差分链数，原生路径的 `bsdiff_worker_s` 累加各批调用耗时。旧版扩展缺少批量接口时会使用 Python 后端。

`threads` 为 1–256 的 u64。调用期间释放 GIL，每个补丁的三个 BZip2 流可并行解压，同一条链按顺序合并。多个 Python 线程可并发调用同一 `Merger`。单个输入文件、输出文件和解压块各限制为 512 MiB。CI 同时检查中间目标 MD5 和最终资源的长度及 MD5。

### 纹理噪点过滤

构建默认开启像素比较。使用 `--policy` 传入以下 JSON 可调整阈值。将 `filter_reencode_noise` 设为布尔值 `false` 可恢复仅按原始字节差异筛选的行为，字符串 `"false"` 会报错。

```json
{
  "filter_reencode_noise": true,
  "noise_pixel_diff_threshold": 8,
  "noise_max_changed_ratio": 0.0005,
  "noise_min_psnr_db": 45.0,
  "noise_max_abs_diff": 12
}
```

- 两侧纹理通过规格检查后，UnityPy 逐对解码最高分辨率的 mip，比较预乘 RGB 及 Alpha。格式、尺寸、mip 数量或流规格不兼容的候选，以及解码失败的候选，保留原有处理策略。像素比较不逐级验证其余 mip。
- 按每像素四通道最大绝对差值判断变化，默认大于 8 计为变化。PSNR 严格大于 45 dB，且变化占比小于 0.05% 或全图最大差值不超过 12 时，候选可判为噪点。计算使用完整精度。
- 为保留大图中的局部修改，从左上角起按 8×8 分块。任一块内至少有 16 个像素的差值超过 `noise_max_abs_diff` 时，保留该纹理。边缘不足一块时仍按实际像素计数。
- `stella_bsmerge` 0.3.0 起提供 `rgba_diff_stats`，在释放 GIL 后单次扫描两张 RGBA 图。未装扩展或扩展版本较旧时自动使用 Pillow。两条路径共用 Python 判定逻辑。`discover` 仅在导出待审纹理预览时生成热力图。

### 下载并发

CNB 自动安装 aria2。本地将 `aria2c` 加入 PATH 后，构建器会用它下载两服的 CDN 索引和未缓存的 `.unity3d` 文件。每个文件最多使用 4 个连接，最小分片为 2 MiB。默认 4 个构建线程同时下载大文件时最多使用 16 个连接。实际并发取决于文件大小和 CDN 对 Range 请求的支持。小清单以及本地未安装 aria2 时的下载使用 HTTPX 单请求。资源文件通过 MD5 校验后才写入缓存。

### 发布和更新

```powershell
uv run python -m http.server 5123 --bind 127.0.0.1 --directory out/site
```

将下面字段合并进游戏的 `client_config.ini`（JSON）。保留无关字段。仅使用独立补丁时，请检查其他 `client_config*.ini`，移除旧代理设置 `LocalResServerUrl` 和 `ReplaceDownloadServerUrl`，并确保端口未被占用。

```json
{
  "PatchResServerUrl": "http://127.0.0.1:5123/patch"
}
```

这里的回环地址只适用于游戏和服务运行在同一设备。Android 真机访问电脑时可在已授权的 USB 调试连接上使用 `adb reverse tcp:5123 tcp:5123`，或使用手机能访问的静态站点地址。iOS 使用设备能访问的静态站点地址。根地址以 `/patch` 结束，平台目录由游戏追加。Windows 请求 `/patch/win/ss_win.mani`；Android 和 iOS 分别生成 `/patch/and/ss_and.mani`、`/patch/ios/ss_ios.mani`，这两个平台尚待真机验证。

```powershell
# 三端更新
uv run stella-builder build --patch-version 2

# 单端更新，不影响其他平台
uv run stella-builder build --platform win --patch-version 3
uv run stella-builder build --platform android --patch-version 3
uv run stella-builder build --platform ios --patch-version 3
```

- 每次发布使用比对应平台当前版本大的正整数。三端构建时需高于三端已有版本。切换目录或部署机器后自行保持版本递增。
- `--mode patch-server` 可以省略。`--platform and` 与 `--platform android` 等价。`--platform ios` 仅构建 iOS，使用国服和国际服各自的 iOS 资源。
- `--out-dir` 默认 `out/site`。`--cache-dir` 默认 `.cache/stella-builder`，原始下载和还原缓存按地区、平台和文件哈希区分。
- 清单列出全部仍需覆盖的资源，客户端根据本地状态增量下载。`--only` 会限制整份清单，仅建议用于独立测试目录。空补丁拒绝发布。旧版未被新清单引用的文件保留在磁盘上。
- 构建会还原官方 BSDIFF40 链，完成纹理和 Live2D 处理、跨包引用检查及落盘回读。支持 `--policy`、`--workers`、`--export-previews`、`--negative-test none|first|all`。预览图会输出在对应平台目录的 `previews/`，只建议在测试站点启用。
- 原有代理数据库、客户端差分、全量离线包和 Worker 导出入口已移除。保留官方安装和 OTA。既有代理客户端与 Worker 发布使用固定的历史构建版本。

### 辅助命令

```powershell
uv run stella-builder scan --platform win --out-json out/scan.json
uv run stella-builder discover --platform and --out-dir out/discover
uv run stella-builder verify out/site --platform win
uv run pytest -v
```

`verify` 默认检查站点中所有已生成的平台清单、文件大小、MD5 和 Unity 解压节点 CRC。扫描与资源发现仍按单个平台执行。

CNB 先运行 `bash scripts/check_versions.sh /tmp/patch-plan`，用 curl 读取两服的索引、主清单及最新有效补丁清单。每个平台独立比较，只有国服和国际服的 `$RES_VER` 都严格大于该平台已发布版本时才构建，输出仍使用国服版本。全部检查通过后才执行计划。计划为空时跳过构建依赖安装、资源下载和发布。

仓库根目录的 `scripts/sync_patches.py` 默认检查 Windows、Android、iOS。可用 `--platforms ios` 仅同步 iOS，或 `--platforms win and` 仅同步 Windows 和 Android。使用 `--dry-run` 只检查版本。

同步时 `--workers` 是所有待更新平台共享的资源处理线程数。默认 4 个名额，三端同时更新时按 Windows 2、Android 1、iOS 1 分配，两端时各 2，单端时全部给该端。设置为 1 可串行构建。各端独立暂存，全部通过校验后统一发布。

同步任务共享 `objects/<前两位>/<MD5>` 缓存。不同平台、服务器或文件名只要内容校验值相同即可复用，原始包与还原结果相同时也只存一份。旧版 `raw`、`resolved` 缓存会在命中并校验后复用。缓存不跨进程协调下载。

### CI 日志统计

搜索 `[metrics]` 查看各端统计。预检另记 `preflight_bytes` 和 `preflight_s`，跳过的平台也有记录。

- `download_bytes` 为该端预检和构建收到的文件内容字节数，包括 CDN 索引和清单。不含协议开销、失败重试的部分数据、工具安装和 Git 流量。
- `raw_hits`、`resolved_hits` 分别统计原始文件、还原结果通过校验的缓存命中次数与查询次数。还原结果命中后无需再查询原始文件。
- `saved_est` 估算缓存避免的下载量，同一平台同一摘要只计一次。还原结果按有效基础包与补丁链大小估算。`cross_platform_est` 是其中由本次其他平台下载或还原的部分，不再累加。
- `build_s` 为单端流水线实际用时，包括扫描、Live2D、其他资源、依赖检查及写清单。`download_worker_s` 和 `bsdiff_worker_s` 累加并发线程耗时，可能超过实际用时，不能直接相减。`published_verify_s` 是发布后回读校验时间。`build_and_verify_wall_s` 包含所有平台的构建、暂存校验、发布和回读，不含预检、安装依赖和 Git 推送。
- 原生后端的 `bsdiff_worker_s` 包含读取缓存文件、合并和逐步 MD5 校验；Python 后端仅计差分应用函数耗时。
