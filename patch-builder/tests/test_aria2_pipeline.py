"""Tests for persistent aria2 JSON-RPC + WebSocket callbacks and callback-driven pipeline scheduling."""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import socket
import struct
import threading
import time

import pytest

from stella_builder.aria2 import Aria2Client, Aria2DownloadSpec, _WS_GUID
from stella_builder.cdn import CdnClient, IndexedFile, RegionSnapshot
from stella_builder.classifier import BuildPolicy, BundlePlan
from stella_builder.manifest import ManifestEntry, ParsedManifest, ResolvedAssetState
from stella_builder.patch_server import PatchBundle
from stella_builder.pipeline import CandidateAsset, ScanResult, run_build_pipeline
from stella_builder.verifier import VerificationResult


class FakeAria2RpcServer:
    """In-process localhost HTTP JSON-RPC + RFC 6455 WebSocket mock of aria2c."""

    def __init__(self, secret: str = "testsecret") -> None:
        self.secret = secret
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self.port = int(self._srv.getsockname()[1])
        self._srv.listen(16)
        self._srv.settimeout(0.2)

        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._gid_seq = 0
        self._ws_clients: list[socket.socket] = []
        self.multicalls: list[list[dict]] = []
        self.tasks: dict[str, dict] = {}
        self.cancelled: list[str] = []
        self.on_add_uri = None  # optional hook: (gid, url, out_path) -> None
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _handle_conn(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(5.0)
            buf = bytearray()
            while b"\r\n\r\n" not in buf:
                chunk = conn.recv(4096)
                if not chunk:
                    conn.close()
                    return
                buf.extend(chunk)
            head, rest = bytes(buf).split(b"\r\n\r\n", 1)
            lines = head.decode("iso-8859-1").split("\r\n")
            headers = {}
            for line in lines[1:]:
                k, sep, v = line.partition(":")
                if sep:
                    headers[k.strip().lower()] = v.strip()

            if headers.get("upgrade", "").lower() == "websocket":
                key = headers["sec-websocket-key"]
                accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
                resp = (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n"
                    "\r\n"
                ).encode("ascii")
                conn.sendall(resp)
                conn.settimeout(None)
                with self._lock:
                    self._ws_clients.append(conn)
                return

            length = int(headers.get("content-length", "0"))
            body = bytearray(rest)
            while len(body) < length:
                chunk = conn.recv(length - len(body))
                if not chunk:
                    break
                body.extend(chunk)
            req = json.loads(body.decode("utf-8"))
            result = self._dispatch_rpc(req["method"], req.get("params", []))
            payload = json.dumps({"jsonrpc": "2.0", "id": req.get("id"), "result": result}).encode("utf-8")
            http_resp = (
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(payload)}\r\n"
                "Connection: close\r\n"
                "\r\n"
            ).encode("ascii") + payload
            conn.sendall(http_resp)
            conn.close()
        except OSError:
            try:
                conn.close()
            except OSError:
                pass

    def _dispatch_rpc(self, method: str, params: list) -> object:
        if method == "aria2.getVersion":
            return {"version": "1.36.0-mock"}
        if method == "aria2.forceShutdown":
            return "OK"
        if method == "aria2.tellStatus":
            gid = params[1]
            info = self.tasks.get(gid, {})
            return {
                "gid": gid,
                "status": info.get("status", "error"),
                "errorCode": info.get("errorCode", "3"),
                "errorMessage": info.get("errorMessage", "Resource not found"),
            }
        if method == "system.multicall":
            calls = params[0]
            with self._lock:
                self.multicalls.append(calls)
            out = []
            for call in calls:
                m = call["methodName"]
                p = call["params"]
                if m == "aria2.addUri":
                    assert p[0] == f"token:{self.secret}"
                    url = p[1][0]
                    opts = p[2]
                    with self._lock:
                        self._gid_seq += 1
                        gid = f"{self._gid_seq:016x}"
                        out_path = Path(opts["dir"]) / opts["out"]
                        self.tasks[gid] = {"url": url, "path": out_path, "status": "active"}
                    if self.on_add_uri is not None:
                        self.on_add_uri(gid, url, out_path)
                    out.append([gid])
                elif m == "aria2.forceRemove":
                    gid = p[1]
                    with self._lock:
                        self.cancelled.append(gid)
                    out.append([gid])
            return out
        raise ValueError(f"Unsupported RPC method: {method}")

    def send_ws_event(self, method: str, gid: str) -> None:
        data = json.dumps({"jsonrpc": "2.0", "method": method, "params": [{"gid": gid}]}).encode("utf-8")
        frame = bytearray([0x81])
        length = len(data)
        if length < 126:
            frame.append(length)
        elif length < 65536:
            frame.append(126)
            frame.extend(struct.pack("!H", length))
        else:
            frame.append(127)
            frame.extend(struct.pack("!Q", length))
        frame.extend(data)
        with self._lock:
            clients = list(self._ws_clients)
        for ws in clients:
            try:
                ws.sendall(bytes(frame))
            except OSError:
                pass

    def complete(self, gid: str, payload: bytes) -> None:
        info = self.tasks[gid]
        info["path"].parent.mkdir(parents=True, exist_ok=True)
        info["path"].write_bytes(payload)
        info["status"] = "complete"
        self.send_ws_event("aria2.onDownloadComplete", gid)

    def fail(self, gid: str, *, partial: bytes | None = None, code: str = "3", message: str = "not found") -> None:
        info = self.tasks[gid]
        if partial is not None:
            info["path"].parent.mkdir(parents=True, exist_ok=True)
            info["path"].write_bytes(partial)
            Path(f"{info['path']}.aria2").write_bytes(b"ctrl")
        info["status"] = "error"
        info["errorCode"] = code
        info["errorMessage"] = message
        self.send_ws_event("aria2.onDownloadError", gid)

    def close(self) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass
        with self._lock:
            for ws in self._ws_clients:
                try:
                    ws.close()
                except OSError:
                    pass
            self._ws_clients.clear()


def test_aria2_batch_submit_and_out_of_order_callbacks(tmp_path: Path) -> None:
    server = FakeAria2RpcServer()
    client = Aria2Client(rpc_port=server.port, rpc_secret=server.secret, spawn_process=False)
    try:
        completed: list[tuple[str, bytes]] = []
        done_evt = threading.Event()

        def on_ok(spec: Aria2DownloadSpec, path: Path) -> None:
            completed.append((spec.key, path.read_bytes()))
            if len(completed) == 3:
                done_evt.set()

        specs = [
            Aria2DownloadSpec("k1", "https://cdn.test/1", tmp_path, "f1"),
            Aria2DownloadSpec("k2", "https://cdn.test/2", tmp_path, "f2"),
            Aria2DownloadSpec("k3", "https://cdn.test/3", tmp_path, "f3"),
        ]
        gids = client.submit_batch(specs, on_complete=on_ok, on_error=lambda s, e: pytest.fail(str(e)))
        assert len(server.multicalls) == 1
        assert len(server.multicalls[0]) == 3

        # Finish in reverse order and confirm callbacks fire immediately in completion order.
        server.complete(gids[2], b"third")
        server.complete(gids[0], b"first")
        server.complete(gids[1], b"second")
        assert done_evt.wait(timeout=5.0)
        assert completed == [("k3", b"third"), ("k1", b"first"), ("k2", b"second")]
    finally:
        client.close()
        server.close()


def test_aria2_error_cleans_partial_and_reports_status(tmp_path: Path) -> None:
    server = FakeAria2RpcServer()
    client = Aria2Client(rpc_port=server.port, rpc_secret=server.secret, spawn_process=False)
    try:
        errors: list[tuple[str, Exception]] = []
        done_evt = threading.Event()

        def on_err(spec: Aria2DownloadSpec, exc: Exception) -> None:
            errors.append((spec.key, exc))
            done_evt.set()

        spec = Aria2DownloadSpec("bad", "https://cdn.test/missing", tmp_path, "missing.bin")
        gids = client.submit_batch([spec], on_complete=lambda s, p: pytest.fail("unexpected ok"), on_error=on_err)
        server.fail(gids[0], partial=b"partial-bytes", code="22", message="HTTP 404")
        assert done_evt.wait(timeout=5.0)
        assert len(errors) == 1
        assert "code=22" in str(errors[0][1])
        assert not (tmp_path / "missing.bin").exists()
        assert not (tmp_path / "missing.bin.aria2").exists()
    finally:
        client.close()
        server.close()


def test_cdn_submit_raw_downloads_deduplicates_inflight_across_callers(tmp_path: Path) -> None:
    server = FakeAria2RpcServer()
    aria2 = Aria2Client(rpc_port=server.port, rpc_secret=server.secret, spawn_process=False)
    cdn = CdnClient(tmp_path)
    cdn._aria2 = "aria2c"
    cdn._aria2_client = aria2
    try:
        payload = b"shared-unity-bundle"
        digest = hashlib.md5(payload).hexdigest()
        entry = IndexedFile("shared.unity3d", "1/00000000000000000000000000000000", digest)

        got_a = threading.Event()
        got_b = threading.Event()
        h1 = cdn.submit_raw_downloads([("cn", "win", entry)], on_file_ready=lambda d: got_a.set())
        h2 = cdn.submit_raw_downloads([("intl", "ios", entry)], on_file_ready=lambda d: got_b.set())

        assert len(h1.gids) == 1
        assert len(h2.gids) == 0  # Attached to in-flight download instead of submitting duplicate
        assert len(server.multicalls) == 1

        server.complete(h1.gids[0], payload)
        assert got_a.wait(timeout=5.0)
        assert got_b.wait(timeout=5.0)
        assert cdn._object_path(digest).read_bytes() == payload
    finally:
        cdn.close()
        server.close()


def test_pipeline_submits_full_list_once_and_runs_phase1_before_phase2_on_callbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = FakeAria2RpcServer()
    aria2 = Aria2Client(rpc_port=server.port, rpc_secret=server.secret, spawn_process=False)
    cdn = CdnClient(tmp_path / "cache")
    cdn._aria2 = "aria2c"
    cdn._aria2_client = aria2

    l2d_cn = b"l2d-cn-data"
    l2d_intl = b"l2d-intl-data"
    icon_cn = b"icon-cn-data"
    icon_intl = b"icon-intl-data"

    def _make_snap(region: str, entries_data: dict[str, bytes]) -> RegionSnapshot:
        index = {}
        assets = {}
        manifest_entries = {}
        for name, data in entries_data.items():
            md5 = hashlib.md5(data).hexdigest()
            index[name] = IndexedFile(name, "1/" + "a" * 32, md5)
            me = ManifestEntry(name=name, md5=md5, size=len(data), crc="123", extra="0")
            manifest_entries[name] = me
            assets[name] = ResolvedAssetState(name=name, layer="IR", base_entry=me, latest_entry=me)
        pm = ParsedManifest(headers={"CLIENT_VER": "1.0.0", "RES_VER": "10"}, patch_files=[], entries=manifest_entries, raw_bytes=b"")
        return RegionSnapshot(region=region, platform="win", index=index, base_manifest=pm, latest_manifest=pm, assets=assets)

    cn_snap = _make_snap("cn", {"char_l2d_1001.unity3d": l2d_cn, "icon_1001.unity3d": icon_cn})
    f_snap = _make_snap("intl", {"char_l2d_1001.unity3d": l2d_intl, "icon_1001.unity3d": icon_intl})

    c_l2d = CandidateAsset("char_l2d_1001.unity3d", "char_l2d", "IR", cn_snap.assets["char_l2d_1001.unity3d"], f_snap.assets["char_l2d_1001.unity3d"])
    c_icon = CandidateAsset("icon_1001.unity3d", "icon", "IR", cn_snap.assets["icon_1001.unity3d"], f_snap.assets["icon_1001.unity3d"])
    scan_res = ScanResult("win", cn_snap, f_snap, [c_icon, c_l2d], [], [])

    monkeypatch.setattr("stella_builder.pipeline.scan_candidates", lambda *a, **kw: scan_res)
    monkeypatch.setattr("stella_builder.pipeline.verify_cross_bundle_references", lambda *a, **kw: (0, 0))

    processed_order: list[tuple[str, set[str] | None]] = []
    l2d_started = threading.Event()
    allow_l2d_finish = threading.Event()

    def fake_process(cdn_arg, cn_s, f_s, cand, policy, out_dir, preview_dir, do_neg, foreign_deps, inputs):
        assert inputs is not None
        if cand.name == "char_l2d_1001.unity3d":
            l2d_started.set()
            assert allow_l2d_finish.wait(timeout=5.0)
            strategy = "rewrite_l2d_cen"
        else:
            strategy = "patch_textures"
        processed_order.append((cand.name, set(foreign_deps) if foreign_deps is not None else None))
        rec = PatchBundle(
            name=cand.name,
            md5=hashlib.md5(inputs[1]).hexdigest(),
            size=len(inputs[1]),
            crc=123,
            tag="0",
            strategy=strategy,
            verification=VerificationResult(
                bundle_name=cand.name,
                strategy=strategy,
                passed=True,
                decompressed_bytes_checked=len(inputs[1]),
                authorized_bytes_changed=1,
                negative_test_passed=True,
                summary="ok",
            ),
        )
        (out_dir / cand.name).write_bytes(inputs[1])
        return rec, BundlePlan(cand.name, cand.family, cand.layer, strategy, "ok"), None

    monkeypatch.setattr("stella_builder.pipeline._process_one_candidate", fake_process)

    payload_by_url = {
        cdn._entry_url("cn", "win", cn_snap.index["char_l2d_1001.unity3d"]): l2d_cn,
        cdn._entry_url("intl", "win", f_snap.index["char_l2d_1001.unity3d"]): l2d_intl,
        cdn._entry_url("cn", "win", cn_snap.index["icon_1001.unity3d"]): icon_cn,
        cdn._entry_url("intl", "win", f_snap.index["icon_1001.unity3d"]): icon_intl,
    }

    try:
        with ThreadPoolExecutor(max_workers=1) as runner:
            build_fut = runner.submit(
                run_build_pipeline,
                platform="win",
                out_dir=tmp_path / "out",
                cache_dir=tmp_path / "cache",
                version=11,
                policy=BuildPolicy(),
                workers=2,
                cdn=cdn,
                log=lambda _msg: None,
            )

            # Wait until the single batch multicall arrives.
            deadline = time.monotonic() + 5.0
            while len(server.multicalls) < 1 and time.monotonic() < deadline:
                time.sleep(0.02)
            assert len(server.multicalls) == 1
            submitted_urls = [call["params"][1][0] for call in server.multicalls[0]]
            assert len(submitted_urls) == 4
            # Phase1 (L2D) files must be ordered before Phase2 (icon) files.
            assert "char_l2d_1001.unity3d" in submitted_urls[0]
            assert "char_l2d_1001.unity3d" in submitted_urls[1]

            gid_by_url = {info["url"]: gid for gid, info in server.tasks.items()}

            # Complete phase2 (icon) files FIRST, then phase1 (l2d) files.
            for url in submitted_urls[2:]:
                server.complete(gid_by_url[url], payload_by_url[url])
            for url in submitted_urls[:2]:
                server.complete(gid_by_url[url], payload_by_url[url])

            # Phase1 starts immediately; phase2 must wait until phase1 finishes.
            assert l2d_started.wait(timeout=5.0)
            time.sleep(0.1)
            assert processed_order == []
            allow_l2d_finish.set()
            build_fut.result(timeout=10.0)

        assert processed_order == [
            ("char_l2d_1001.unity3d", None),
            ("icon_1001.unity3d", {"char_l2d_1001.unity3d"}),
        ]
    finally:
        cdn.close()
        server.close()
