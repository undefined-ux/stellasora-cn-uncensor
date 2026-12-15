"""
mitmproxy addon —— 向星塔旅人资源清单 (.mani) 追加一条"外部资源"条目，
让客户端把配置写到 Documents/client_config.ini（利用 Path.Combine 子目录穿越）。

用法：
    mitmdump -s stella_manifest_mitm.py -p 8080
    mitmproxy -s stella_manifest_mitm.py -p 8080

说明：
  * 不修改 $RES_VER —— 版本门由你自行处理（例如上游清单本身已比客户端本地新，
    或你另外用工具/脚本把响应里的 $RES_VER 改大）。
  * 命中任意以 .mani 结尾的 200 响应，在末尾追加：
        client_config.ini|<md5>|<size>|@<TAG>|
  * 客户端会去请求 <下载根>/client_config.ini，本脚本直接返回配置内容，
    因此不需要另外架设资源服务器。
  * 仅用于你自己的测试设备/账号。
"""

import hashlib
import os

from mitmproxy import http

# ---------------------------------------------------------------------------
# 可调参数
# ---------------------------------------------------------------------------
# 要写入 Documents/client_config.ini 的内容（注意转义）
CONFIG_JSON = os.environ.get(
    "STELLA_CONFIG_JSON",
    '{"PatchResServerUrl": "https://xtlr.genermanium.top/patch"}',
)

# 最终落盘的文件名，同时也是清单条目名、下载 URL 的最后一段
ENTRY_NAME = os.environ.get("STELLA_ENTRY_NAME", "client_config.ini")

# 外部资源标签（会作为存储子目录参与 Path.Combine(base, tag)）。
# ".."  = 从存储根上跳一级；如果实际目录层级不同，可改 "../.." 等；
# 也可填绝对路径（需要设备沙盒 UUID），例如：
#   /var/mobile/Containers/Data/Application/<UUID>/Documents
TAG = os.environ.get("STELLA_TAG", "..")

MANIFEST_SUFFIX = ".mani"

PAYLOAD = CONFIG_JSON.encode("utf-8")
PAYLOAD_MD5 = hashlib.md5(PAYLOAD).hexdigest()
PAYLOAD_SIZE = len(PAYLOAD)

ENTRY_LINE = f"{ENTRY_NAME}|{PAYLOAD_MD5}|{PAYLOAD_SIZE}|@{TAG}|\n"


def _path(flow: http.HTTPFlow) -> str:
    return flow.request.path.split("?", 1)[0]


def request(flow: http.HTTPFlow) -> None:
    """客户端请求 <下载根>/client_config.ini 时直接返回配置内容。"""
    if flow.request.method not in ("GET", "HEAD"):
        return
    path = _path(flow)
    if path.endswith(MANIFEST_SUFFIX):
        return
    if not (path == f"/{ENTRY_NAME}" or path.endswith(f"/{ENTRY_NAME}")):
        return
    flow.response = http.Response.make(
        200,
        PAYLOAD,
        {
            "Content-Type": "application/octet-stream",
            "Cache-Control": "no-store",
        },
    )
    print(f"[stella] 返回配置内容 {flow.request.pretty_url} "
          f"(md5={PAYLOAD_MD5} size={PAYLOAD_SIZE})")


def response(flow: http.HTTPFlow) -> None:
    """向 .mani 响应追加一条外部资源条目。"""
    if not _path(flow).endswith(MANIFEST_SUFFIX):
        return
    if flow.response is None or flow.response.status_code != 200:
        return

    text = flow.response.get_text(strict=False)
    if not text:
        return

    # 已追加过则跳过（同一响应被多次处理时）
    if f"{ENTRY_NAME}|" in text:
        return

    if not text.endswith("\n"):
        text += "\n"
    text += ENTRY_LINE

    # 避免 Content-Encoding 与改写后的明文正文不一致
    if "content-encoding" in flow.response.headers:
        del flow.response.headers["content-encoding"]
    flow.response.headers["cache-control"] = "no-store"
    flow.response.set_text(text)

    print(f"[stella] 已追加条目 -> {flow.request.pretty_url}")
    print(f"[stella]   {ENTRY_LINE.strip()}")


def load(loader) -> None:
    print(f"[stella] 已加载：ENTRY={ENTRY_NAME} TAG={TAG} "
          f"md5={PAYLOAD_MD5} size={PAYLOAD_SIZE}")
    print("[stella] 注意：未修改 $RES_VER，请自行保证清单被客户端视为新版本。")
