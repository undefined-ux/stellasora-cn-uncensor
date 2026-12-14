"""Persistent aria2c JSON-RPC daemon with one-shot batch submission and WebSocket callbacks."""
from __future__ import annotations

import atexit
import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import itertools
import json
import logging
import os
from pathlib import Path
import secrets
import shutil
import socket
import struct
import subprocess
import threading
import time
from typing import Callable, Sequence
import weakref

import httpx

logger = logging.getLogger(__name__)

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MULTICALL_CHUNK = 500


@dataclass(frozen=True)
class Aria2DownloadSpec:
    """One file to submit to aria2c."""

    key: str
    url: str
    out_dir: Path
    out_name: str


@dataclass
class _PendingEntry:
    spec: Aria2DownloadSpec
    on_complete: Callable[[Aria2DownloadSpec, Path], None]
    on_error: Callable[[Aria2DownloadSpec, Exception], None]
    started_at: float


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise EOFError("WebSocket connection closed")
        buf.extend(chunk)
    return bytes(buf)


class _JsonRpcWebSocket:
    """Minimal RFC 6455 client for receiving aria2c JSON-RPC notifications on localhost."""

    def __init__(self, host: str, port: int, path: str = "/jsonrpc", timeout: float = 10.0) -> None:
        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._send_lock = threading.Lock()
        try:
            self._handshake(host, port, path)
            self._sock.settimeout(None)
        except Exception:
            self.close()
            raise

    def _handshake(self, host: str, port: int, path: str) -> None:
        nonce = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {nonce}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        ).encode("ascii")
        self._sock.sendall(request)

        header_buf = bytearray()
        while b"\r\n\r\n" not in header_buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("EOF during WebSocket handshake")
            header_buf.extend(chunk)
            if len(header_buf) > 65536:
                raise ConnectionError("WebSocket handshake headers too large")

        head, extra = bytes(header_buf).split(b"\r\n\r\n", 1)
        lines = head.decode("iso-8859-1").split("\r\n")
        if not lines or " 101 " not in lines[0]:
            raise ConnectionError(f"WebSocket handshake rejected: {lines[0] if lines else ''!r}")
        headers: dict[str, str] = {}
        for line in lines[1:]:
            k, sep, v = line.partition(":")
            if sep:
                headers[k.strip().lower()] = v.strip()
        expected = base64.b64encode(hashlib.sha1((nonce + _WS_GUID).encode("ascii")).digest()).decode("ascii")
        if headers.get("sec-websocket-accept") != expected:
            raise ConnectionError("Invalid Sec-WebSocket-Accept from aria2c")
        self._extra = bytearray(extra)

    def _read_bytes(self, count: int) -> bytes:
        if self._extra:
            take = min(count, len(self._extra))
            out = bytes(self._extra[:take])
            del self._extra[:take]
            if take == count:
                return out
            return out + _recv_exact(self._sock, count - take)
        return _recv_exact(self._sock, count)

    def _send_frame(self, opcode: int, payload: bytes = b"") -> None:
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        with self._send_lock:
            self._sock.sendall(bytes(header) + masked)

    def recv_json(self) -> dict | None:
        """Read the next JSON text message, or return None on clean close."""
        fragments: list[bytes] = []
        while True:
            b1, b2 = self._read_bytes(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_bytes(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_bytes(8))[0]
            mask = self._read_bytes(4) if masked else b""
            payload = self._read_bytes(length) if length else b""
            if masked:
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))

            if opcode == 0x8:  # Close
                try:
                    self._send_frame(0x8, b"")
                except OSError:
                    pass
                return None
            if opcode == 0x9:  # Ping
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode in (0x0, 0x1, 0x2):
                fragments.append(payload)
                if fin:
                    raw = b"".join(fragments)
                    fragments.clear()
                    return json.loads(raw.decode("utf-8"))

    def close(self) -> None:
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass


_LIVE_CLIENTS: weakref.WeakSet[Aria2Client] = weakref.WeakSet()


def _cleanup_live_clients() -> None:
    for client in list(_LIVE_CLIENTS):
        try:
            client.close()
        except Exception:
            pass


atexit.register(_cleanup_live_clients)


class Aria2Client:
    """Manages a single persistent aria2c RPC process with batch submission and event callbacks."""

    def __init__(
        self,
        aria2_bin: str | None = None,
        *,
        timeout: float = 60.0,
        max_retries: int = 4,
        max_concurrent_downloads: int = 16,
        split: int = 4,
        max_connection_per_server: int = 4,
        callback_workers: int = 4,
        rpc_port: int | None = None,
        rpc_secret: str | None = None,
        spawn_process: bool = True,
    ) -> None:
        self._aria2_bin = aria2_bin or shutil.which("aria2c")
        if spawn_process and not self._aria2_bin:
            raise FileNotFoundError("aria2c executable not found")
        self._timeout = max(1, int(timeout))
        self._max_retries = max(1, int(max_retries))
        self._max_concurrent = max(1, int(max_concurrent_downloads))
        self._split = max(1, int(split))
        self._max_conn_per_server = max(1, int(max_connection_per_server))
        self._spawn_process = spawn_process
        self._port = rpc_port or _pick_free_port()
        self._secret = rpc_secret if rpc_secret is not None else secrets.token_hex(16)
        self._rpc_url = f"http://127.0.0.1:{self._port}/jsonrpc"

        self._proc: subprocess.Popen | None = None
        self._http = httpx.Client(http2=False, timeout=max(30.0, float(timeout)))
        self._ws: _JsonRpcWebSocket | None = None
        self._event_thread: threading.Thread | None = None
        self._callbacks = ThreadPoolExecutor(max_workers=max(1, callback_workers), thread_name_prefix="aria2-cb")

        self._lock = threading.Lock()
        self._started = False
        self._closed = False
        self._rpc_seq = itertools.count(1)
        self._pending: dict[str, _PendingEntry] = {}
        self._early_events: dict[str, str] = {}
        _LIVE_CLIENTS.add(self)

    @property
    def rpc_url(self) -> str:
        return self._rpc_url

    def start(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("Aria2Client is already closed")
            if self._started:
                return
            if self._spawn_process:
                assert self._aria2_bin is not None
                cmd = [
                    self._aria2_bin,
                    "--enable-rpc=true",
                    "--rpc-listen-all=false",
                    f"--rpc-listen-port={self._port}",
                    f"--rpc-secret={self._secret}",
                    "--rpc-max-request-size=16M",
                    "--no-conf=true",
                    "--file-allocation=none",
                    f"--max-concurrent-downloads={self._max_concurrent}",
                    f"--split={self._split}",
                    f"--max-connection-per-server={self._max_conn_per_server}",
                    "--min-split-size=2M",
                    "--continue=false",
                    "--auto-file-renaming=false",
                    "--allow-overwrite=true",
                    f"--timeout={self._timeout}",
                    f"--max-tries={self._max_retries}",
                    "--retry-wait=2",
                    "--summary-interval=0",
                    "--console-log-level=warn",
                    "--download-result=hide",
                    f"--stop-with-process={os.getpid()}",
                ]
                self._proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )
            self._wait_ready()
            self._ws = _JsonRpcWebSocket("127.0.0.1", self._port, "/jsonrpc", timeout=10.0)
            self._event_thread = threading.Thread(
                target=self._event_loop,
                name="aria2-events",
                daemon=True,
            )
            self._event_thread.start()
            self._started = True

    def _wait_ready(self) -> None:
        deadline = time.monotonic() + 10.0
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            if self._proc is not None and self._proc.poll() is not None:
                stderr = ""
                if self._proc.stderr is not None:
                    stderr = self._proc.stderr.read().decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"aria2c exited prematurely (code={self._proc.returncode}): {stderr}")
            try:
                self._rpc_call("aria2.getVersion", [])
                return
            except Exception as exc:
                last_err = exc
                time.sleep(0.05)
        raise RuntimeError(f"Timed out waiting for aria2c RPC on port {self._port}: {last_err!r}")

    def _next_id(self) -> str:
        return f"stella-{next(self._rpc_seq)}"

    def _rpc_call(self, method: str, params: list) -> object:
        full_params = [f"token:{self._secret}", *params] if self._secret and method != "system.multicall" else params
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": method,
            "params": full_params,
        }
        resp = self._http.post(self._rpc_url, json=payload)
        resp.raise_for_status()
        body = resp.json()
        if "error" in body:
            err = body["error"]
            raise IOError(f"aria2 RPC {method} failed: {err}")
        return body["result"]

    def submit_batch(
        self,
        specs: Sequence[Aria2DownloadSpec],
        on_complete: Callable[[Aria2DownloadSpec, Path], None],
        on_error: Callable[[Aria2DownloadSpec, Exception], None],
    ) -> list[str]:
        """Submit all specs in one-shot system.multicall batches and return their aria2 GIDs."""
        if not specs:
            return []
        self.start()
        all_gids: list[str] = []
        now = time.monotonic()

        for offset in range(0, len(specs), _MULTICALL_CHUNK):
            chunk = specs[offset : offset + _MULTICALL_CHUNK]
            calls = []
            for spec in chunk:
                spec.out_dir.mkdir(parents=True, exist_ok=True)
                add_params: list = []
                if self._secret:
                    add_params.append(f"token:{self._secret}")
                add_params.append([spec.url])
                add_params.append(
                    {
                        "dir": str(spec.out_dir.resolve()),
                        "out": spec.out_name,
                        "allow-overwrite": "true",
                        "auto-file-renaming": "false",
                    }
                )
                calls.append({"methodName": "aria2.addUri", "params": add_params})

            results = self._rpc_call("system.multicall", [calls])
            if not isinstance(results, list) or len(results) != len(chunk):
                raise IOError(f"Unexpected system.multicall response length from aria2c: {results!r}")

            to_dispatch: list[tuple[str, str, _PendingEntry]] = []
            with self._lock:
                for spec, item in zip(chunk, results, strict=True):
                    if isinstance(item, dict) and "faultString" in item:
                        raise IOError(f"aria2.addUri failed for {spec.url}: {item['faultString']}")
                    gid = item[0] if isinstance(item, list) else str(item)
                    all_gids.append(gid)
                    entry = _PendingEntry(spec=spec, on_complete=on_complete, on_error=on_error, started_at=now)
                    early = self._early_events.pop(gid, None)
                    if early is not None:
                        to_dispatch.append((gid, early, entry))
                    else:
                        self._pending[gid] = entry

            for gid, method, entry in to_dispatch:
                self._dispatch_event(gid, method, entry)

        return all_gids

    def cancel(self, gids: Sequence[str]) -> None:
        """Best-effort cancellation of still-queued or active GIDs."""
        if not gids:
            return
        with self._lock:
            if not self._started or self._closed:
                return
            targets = [gid for gid in gids if gid in self._pending]
            for gid in targets:
                self._pending.pop(gid, None)
        if not targets:
            return
        calls = []
        for gid in targets:
            params: list = [f"token:{self._secret}", gid] if self._secret else [gid]
            calls.append({"methodName": "aria2.forceRemove", "params": params})
        try:
            self._rpc_call("system.multicall", [calls])
        except Exception:
            pass

    def _event_loop(self) -> None:
        assert self._ws is not None
        try:
            while True:
                msg = self._ws.recv_json()
                if msg is None:
                    break
                method = msg.get("method")
                if method not in ("aria2.onDownloadComplete", "aria2.onDownloadError", "aria2.onDownloadStop"):
                    continue
                params = msg.get("params") or []
                if not params or not isinstance(params[0], dict):
                    continue
                gid = params[0].get("gid")
                if not gid:
                    continue
                with self._lock:
                    entry = self._pending.pop(gid, None)
                    if entry is None:
                        self._early_events[gid] = method
                        continue
                self._dispatch_event(gid, method, entry)
        except Exception as exc:
            if not self._closed:
                logger.warning("aria2 event stream terminated unexpectedly: %r", exc)
        finally:
            self._fail_remaining(IOError("aria2c event stream closed before all downloads completed"))

    def _dispatch_event(self, gid: str, method: str, entry: _PendingEntry) -> None:
        self._callbacks.submit(self._handle_event, gid, method, entry)

    def _handle_event(self, gid: str, method: str, entry: _PendingEntry) -> None:
        dest = entry.spec.out_dir / entry.spec.out_name
        if method == "aria2.onDownloadComplete":
            try:
                entry.on_complete(entry.spec, dest)
            except Exception as exc:
                self._cleanup_partial(dest)
                entry.on_error(entry.spec, exc)
            return

        self._cleanup_partial(dest)
        detail = self._describe_error(gid, method)
        entry.on_error(entry.spec, IOError(f"aria2 download failed for {entry.spec.url}: {detail}"))

    def _describe_error(self, gid: str, method: str) -> str:
        try:
            status = self._rpc_call("aria2.tellStatus", [gid, ["errorCode", "errorMessage", "status"]])
            if isinstance(status, dict):
                code = status.get("errorCode", "")
                msg = status.get("errorMessage", "")
                return f"{method} (code={code}, message={msg!r})"
        except Exception:
            pass
        return method

    @staticmethod
    def _cleanup_partial(dest: Path) -> None:
        dest.unlink(missing_ok=True)
        Path(f"{dest}.aria2").unlink(missing_ok=True)

    def _fail_remaining(self, exc: Exception) -> None:
        with self._lock:
            remaining = list(self._pending.values())
            self._pending.clear()
        for entry in remaining:
            self._cleanup_partial(entry.spec.out_dir / entry.spec.out_name)
            try:
                entry.on_error(entry.spec, exc)
            except Exception:
                logger.exception("Error inside aria2 on_error callback for %s", entry.spec.key)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            started = self._started
            ws = self._ws
            proc = self._proc

        if started and proc is not None and proc.poll() is None:
            try:
                self._rpc_call("aria2.forceShutdown", [])
            except Exception:
                pass
        if ws is not None:
            ws.close()
        if self._event_thread is not None and self._event_thread.is_alive():
            self._event_thread.join(timeout=2.0)
        if proc is not None:
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
            if proc.stderr is not None:
                proc.stderr.close()
        self._callbacks.shutdown(wait=True, cancel_futures=True)
        self._http.close()

    def __enter__(self) -> Aria2Client:
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
