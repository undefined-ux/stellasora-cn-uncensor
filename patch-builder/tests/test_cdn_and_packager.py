from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import subprocess
import threading

import httpx
import pytest

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from stella_builder.cdn import CdnClient, IndexedFile, decode_cdn_index


def _encode_varint(val: int) -> bytes:
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _encode_len_field(field_num: int, data: bytes) -> bytes:
    tag = (field_num << 3) | 2
    return _encode_varint(tag) + _encode_varint(len(data)) + data


def _encode_varint_field(field_num: int, val: int) -> bytes:
    tag = (field_num << 3) | 0
    return _encode_varint(tag) + _encode_varint(val)


def test_decode_cdn_index_roundtrip() -> None:
    key = "Xf&FRcsYm48cJ2A@"
    iv = b"0123456789abcdef"
    entry = (
        _encode_len_field(1, b"icon-0.unity3d")
        + _encode_len_field(2, b"af027bc8c9219b941adb1c93cfb6d5be")
        + _encode_varint_field(3, 140)
        + _encode_len_field(4, b"73787d6612412a5fcc174839413f276d")
    )
    plaintext = _encode_len_field(1, entry)
    padder = padding.PKCS7(128).padder()
    padded = padder.update(plaintext) + padder.finalize()
    cipher = Cipher(algorithms.AES(key.encode("utf-8")), modes.CBC(iv))
    enc = cipher.encryptor()
    blob = iv + enc.update(padded) + enc.finalize()

    decoded = decode_cdn_index(blob, key)
    assert "icon-0.unity3d" in decoded
    assert decoded["icon-0.unity3d"].folder == "140/73787d6612412a5fcc174839413f276d"
    assert decoded["icon-0.unity3d"].checksum == "af027bc8c9219b941adb1c93cfb6d5be"


def test_aria2_checks_content_before_caching(tmp_path):
    from test_aria2_pipeline import FakeAria2RpcServer
    from stella_builder.aria2 import Aria2Client

    server = FakeAria2RpcServer()
    aria2 = Aria2Client(rpc_port=server.port, rpc_secret=server.secret, spawn_process=False)
    cdn = CdnClient(tmp_path)
    cdn._aria2 = "aria2c"
    cdn._aria2_client = aria2
    entry = IndexedFile("asset.unity3d", "folder", hashlib.md5(b"valid").hexdigest())
    payloads = iter([b"corrupt", b"valid"])

    def on_add(gid, _url, _path):
        threading.Timer(0.01, server.complete, args=(gid, next(payloads))).start()

    server.on_add_uri = on_add
    try:
        with pytest.raises(IOError, match="MD5 mismatch"):
            cdn.fetch_indexed_file("cn", "win", entry)
        assert not list(tmp_path.rglob(entry.checksum))
        assert cdn.fetch_indexed_file("cn", "win", entry) == b"valid"
        assert cdn.fetch_indexed_file("cn", "win", entry) == b"valid"
    finally:
        cdn.close()
        server.close()


def test_aria2_failure_discards_partial_file(tmp_path):
    from test_aria2_pipeline import FakeAria2RpcServer
    from stella_builder.aria2 import Aria2Client

    server = FakeAria2RpcServer()
    aria2 = Aria2Client(rpc_port=server.port, rpc_secret=server.secret, spawn_process=False)
    cdn = CdnClient(tmp_path)
    cdn._aria2 = "aria2c"
    cdn._aria2_client = aria2
    partial_paths: list[Path] = []

    def on_add(gid, _url, out_path):
        partial_paths.append(out_path)
        threading.Timer(0.01, lambda: server.fail(gid, partial=b"partial")).start()

    server.on_add_uri = on_add
    try:
        with pytest.raises(IOError, match="aria2 download failed"):
            cdn._download("https://example.test/asset.unity3d")
        assert partial_paths and not partial_paths[0].exists()
    finally:
        cdn.close()
        server.close()


def test_no_aria2_uses_plain_http(tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _: None)
    cdn = CdnClient(tmp_path)

    def reply(request):
        assert "range" not in request.headers
        return httpx.Response(200, content=b"abcdef")

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        cdn._local.client = client
        assert cdn._download("https://example.test/a") == b"abcdef"


def test_concurrent_platforms_deduplicate_only_matching_content(tmp_path, monkeypatch):
    cdn = CdnClient(tmp_path)
    calls = []
    barrier = threading.Barrier(3, timeout=5)

    def download(url):
        calls.append(url)
        return b"shared" if len(calls) == 1 else b"distinct"

    def fetch(code):
        barrier.wait()
        entry = IndexedFile(code + ".unity3d", "folder", hashlib.md5(b"shared").hexdigest())
        return cdn.fetch_indexed_file("intl" if code == "ios" else "cn", code, entry)

    monkeypatch.setattr(cdn, "_download", download)
    with ThreadPoolExecutor(max_workers=3) as pool:
        assert list(pool.map(fetch, ("win", "and", "ios"))) == [b"shared"] * 3
    assert len(calls) == 1
    totals = [cdn.stats.snapshot(p) for p in ("win", "and", "ios")]
    assert sum(s["raw_hits"] for s in totals) == 2
    assert sum(s["download_bytes"] for s in totals) == 6
    assert sum(s["cross_platform_bytes"] for s in totals) == 12
    entry = IndexedFile("win.unity3d", "folder", hashlib.md5(b"distinct").hexdigest())
    assert cdn.fetch_indexed_file("cn", "win", entry) == b"distinct"
    assert len(calls) == 2


def test_raw_and_resolved_assets_share_verified_legacy_cache(tmp_path, monkeypatch):
    from stella_builder.cdn import RegionSnapshot
    from stella_builder.manifest import ResolvedAssetState, parse_manifest

    name = "icon.unity3d"
    digest = hashlib.md5(b"asset").hexdigest()
    legacy = tmp_path / "raw" / "cn" / "win" / f"{name}.{digest}"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"asset")
    cdn = CdnClient(tmp_path)
    monkeypatch.setattr(cdn, "_download", lambda url: pytest.fail("unexpected download"))
    assert cdn.fetch_indexed_file("cn", "win", IndexedFile(name, "folder", digest)) == b"asset"
    manifest = parse_manifest(f"{name}|{digest}|5|0|tag\n".encode())
    entry = manifest.entries[name]
    snapshot = RegionSnapshot("intl", "ios", {}, manifest, manifest,
                              {name: ResolvedAssetState(name, "IR", entry, entry)})
    assert cdn.fetch_latest_asset(snapshot, name) == b"asset"
    assert len(list(tmp_path.rglob(digest))) == 1
    assert cdn.fetch_latest_asset(snapshot, name) == b"asset"
    stats = cdn.stats.snapshot("ios")
    assert stats["resolved_hits"] == 2
    assert stats["saved_bytes"] == 5
    assert stats["cross_platform_bytes"] == stats["download_bytes"] == 0


def test_estimated_transfer_uses_active_chain_not_reconstructed_size():
    from stella_builder.manifest import ManifestEntry, PatchFileRecord, ResolvedAssetState
    from stella_builder.metrics import source_size

    base = ManifestEntry("test", "a", 100)
    latest = ManifestEntry("test", "b", 200)
    delta = PatchFileRecord(2, "U", "patch", "test", "c", 12, "b")
    replacement = PatchFileRecord(1, "N", "full", "test", "d", 150, "d")
    assert source_size(ResolvedAssetState("test", "PS", base, latest, [delta])) == 112
    assert source_size(ResolvedAssetState("test", "PS", base, latest, [replacement, delta])) == 162
