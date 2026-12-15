# 星塔旅人国服反和谐补丁



[![Build Patch](https://github.com/undefined-ux/stellasora-cn-uncensor/actions/workflows/build-patch.yml/badge.svg)](https://github.com/undefined-ux/stellasora-cn-uncensor/actions/workflows/build-patch.yml)

[![Windows](https://img.shields.io/endpoint?url=https%3A%2F%2Fxtlr.genermanium.top%2Fbadge%2Fwin&logo=windows)](https://xtlr.genermanium.top/patch/win/ss_win.mani)
[![Android](https://img.shields.io/endpoint?url=https%3A%2F%2Fxtlr.genermanium.top%2Fbadge%2Fand&logo=android)](https://xtlr.genermanium.top/patch/and/ss_and.mani)
[![iOS](https://img.shields.io/endpoint?url=https%3A%2F%2Fxtlr.genermanium.top%2Fbadge%2Fios&logo=apple)](https://xtlr.genermanium.top/patch/ios/ss_ios.mani)

---

> [!IMPORTANT]
> 
> 本项目完全在OpenAI/Google/Deepseek星塔许愿得来，并未**Review任何代码** 本人不对内容可靠性做任何保证 可能存在未预期的结果

---
## 使用说明

### Windows / Android

1. - Windows: 打开游戏目录 `<游戏安装位置>\StellaSora_CN\`（默认路径为 `C:\YostarGames\StellaSora_CN`）
   - Android: 打开设备目录 `/storage/emulated/0/Android/data/com.RoamingStar.StellaSora/files/`

2. 默认情况下不存在 `client_config.ini`，直接新建该文件并写入下方 JSON；若已存在，请将字段合并进去并保留其他无关字段。
3. 保存后重启游戏 游戏会自动拉取补丁 可能存在拉取不成功的情况 需要重启游戏直到不再进行资源更新

```json
{
  "PatchResServerUrl": "https://xtlr.genermanium.top/patch"
}
```

> 支持官方启动器与正常 OTA 更新；如需还原，删除 `client_config.ini` 或移除 `PatchResServerUrl` 字段即可。
> 
> Patch需要手动移除安装目录内的`PatchStore`文件夹内容 移除配置不会自动移除Patch

---

### iOS

> [!TIP]
> 
> 由于iOS沙盒限制, 默认情况下无法写入配置文件 故使用该方案利用官方下载时的路径穿越漏洞来完成配置文件持久化  
> 若有访问应用沙盒内目录/Documents文件夹权限 可跳过该步骤 直接向内写入`client_config.ini` 内容与Android/Windows相同

> [!CAUTION]
> 
> 由于缺乏设备 iOS端完全未测试 可能无法使用

1. 首先清除游戏数据（卸载重装或清理本地资源缓存），确保客户端重新拉取官方清单。
2. 下载下方对应电脑系统的 `ios-mitm` 安装包并解压，Windows 双击 `start.bat`，macOS / Linux 运行 `./start.sh`（监听 `8080` 端口）。
3. 手机与电脑连接同一局域网，在 iOS Wi-Fi 代理中填入电脑局域网 IP 与端口 `8080`，访问 `http://mitm.it` 安装并在「设置 → 通用 → 关于本机 → 证书信任设置」中信任 mitmproxy CA 证书。
4. 启动游戏，等待客户端自动写入 `client_config.ini` 并完成资源更新后，即可关闭手机代理。

**下载 iOS MITM 安装包**

| 系统 | 下载链接(国内cnb镜像) | 下载链接(Github Release) | 
| --- | --- | --- |
| Windows (x64) | [ios-mitm-windows-x64.zip](https://cnb.cool/undefined-ux/stellasora-cn-uncensor/-/releases/download/ios-mitm/ios-mitm-windows-x64.zip) | [ios-mitm-windows-x64.zip](https://github.com/undefined-ux/stellasora-cn-uncensor/releases/download/ios-mitm/ios-mitm-windows-x64.zip) |
| macOS (Apple Silicon) | [ios-mitm-macos-arm64.tar.gz](https://cnb.cool/undefined-ux/stellasora-cn-uncensor/-/releases/download/ios-mitm/ios-mitm-macos-arm64.tar.gz) | [ios-mitm-macos-arm64.tar.gz](https://github.com/undefined-ux/stellasora-cn-uncensor/releases/download/ios-mitm/ios-mitm-macos-arm64.tar.gz) |
| macOS (Intel) | [ios-mitm-macos-x64.tar.gz](https://cnb.cool/undefined-ux/stellasora-cn-uncensor/-/releases/download/ios-mitm/ios-mitm-macos-x64.tar.gz) | [ios-mitm-macos-x64.tar.gz](https://github.com/undefined-ux/stellasora-cn-uncensor/releases/download/ios-mitm/ios-mitm-macos-x64.tar.gz) |
| Linux (x64) | [ios-mitm-linux-x64.tar.gz](https://cnb.cool/undefined-ux/stellasora-cn-uncensor/-/releases/download/ios-mitm/ios-mitm-linux-x64.tar.gz) | [ios-mitm-linux-x64.tar.gz](https://github.com/undefined-ux/stellasora-cn-uncensor/releases/download/ios-mitm/ios-mitm-linux-x64.tar.gz) |

**手动使用脚本（已安装 `mitmproxy`）：**

```bash
STELLA_CONFIG_JSON='{"PatchResServerUrl":"https://xtlr.genermanium.top/patch"}' mitmdump -s ios-mitm/stella_manifest_mitm.py -p 8080
```

配置写入成功后无需保持代理，后续正常启动游戏即可增量拉取反和谐补丁。
