# Stella Sora iOS MITM Helper

内置 `mitmdump` 与 `stella_manifest_mitm.py`，用于在 iOS 端自动写入 `Documents/client_config.ini`。

## 使用步骤

1. 在 iOS 设备上清除游戏数据（卸载重装或清理本地资源缓存）。
2. 在电脑上运行本工具：
   - **Windows**：双击 `start.bat`
   - **macOS / Linux**：终端执行 `./start.sh`
3. 手机与电脑连接同一局域网，在 iOS Wi-Fi 设置中配置 HTTP 代理为电脑局域网 IP 和端口 `8080`。
4. 在 iOS Safari 访问 `http://mitm.it` 安装描述文件，并前往「设置 → 通用 → 关于本机 → 证书信任设置」信任 mitmproxy CA 证书。
5. 启动游戏并等待资源更新完成，完成后即可关闭手机代理。

## 可选环境变量

- `PORT`：监听端口，默认 `8080`。
- `STELLA_CONFIG_JSON`：写入 `client_config.ini` 的 JSON 内容，默认 `{"PatchResServerUrl": "https://xtlr.genermanium.top/patch"}`。
