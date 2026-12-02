from __future__ import annotations

import hashlib
import json
from pathlib import Path
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
import pytest

from stella_builder.cdn import decode_cdn_index
from stella_builder.db import lookup_route_by_path, read_routes_db, write_routes_db
from stella_builder.pipeline import verify_output_dir
from stella_builder.verifier import VerificationError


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


def test_routes_db_and_verify_proxy_mode(tmp_path: Path) -> None:
    db_path = tmp_path / "routes.db"
    write_routes_db(
        db_path,
        {"schema_version": "1", "mode": "proxy", "platform": "win"},
        [
            {
                "filename": "char_2d_10801.unity3d",
                "platform": "win",
                "family": "char_2d",
                "layer": "IR",
                "action": "alias",
                "strategy": "reuse_foreign",
                "request_path": "/res/win/char_2d_10801.unity3d",
                "cn_request_path": "/res/win/124/aaaa/char_2d_10801.unity3d",
                "proxy_target": "https://nova-static.stargazer-games.com/res/win/124/bbbb/char_2d_10801.unity3d",
                "cn_upstream_url": "https://nova-static.yostar.cn/res/win/124/aaaa/char_2d_10801.unity3d",
                "foreign_upstream_url": "https://nova-static.stargazer-games.com/res/win/124/bbbb/char_2d_10801.unity3d",
                "official_md5": "a" * 32,
                "official_size": 100,
                "official_crc": "123",
                "target_md5": "b" * 32,
                "target_sha256": "c" * 64,
                "target_size": 80,
                "target_crc": "456",
                "recipe_json": '{"op":"reuse_foreign"}',
                "exceptions_json": "[]",
            }
        ],
    )

    meta, rows = read_routes_db(db_path)
    assert meta["mode"] == "proxy"
    assert len(rows) == 1
    assert lookup_route_by_path(db_path, "/res/win/char_2d_10801.unity3d")["action"] == "alias"
    assert lookup_route_by_path(db_path, "/res/win/124/aaaa/char_2d_10801.unity3d")["filename"] == "char_2d_10801.unity3d"

    stats = verify_output_dir(tmp_path)
    assert stats == {"total_routes": 1, "alias_count": 1, "delta_count": 0, "local_count": 0, "local_bytes": 0}

    # If a local file accidentally exists for an alias route in proxy mode, verifier must reject it
    (tmp_path / "overlays").mkdir()
    (tmp_path / "overlays" / "char_2d_10801.unity3d").write_bytes(b"should-not-exist")
    with pytest.raises(VerificationError, match="must not have a local file"):
        verify_output_dir(tmp_path)


def test_verify_output_dir_full_pack_detects_tampering(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    full_dir = data_dir / "full"
    full_dir.mkdir(parents=True)

    artifact = b"fake-unityfs-payload"
    (full_dir / "icon-0.unity3d").write_bytes(artifact)
    off_md5 = "a" * 32
    post_md5 = hashlib.md5(artifact).hexdigest()
    post_sha = hashlib.sha256(artifact).hexdigest()

    manifest_bytes = f"full\ticon-0.unity3d\tPS\t{off_md5}\t{post_md5}\ticon-0.unity3d\n".encode("utf-8")
    (data_dir / "manifest.tsv").write_bytes(manifest_bytes)
    (data_dir / "game_version.txt").write_text("GAME_VER=2.1.1\n", encoding="utf-8")
    profile = {
        "schema": 1,
        "gameVersion": "2.1.1",
        "manifestSha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "targets": [
            {
                "layer": "PS",
                "name": "icon-0.unity3d",
                "official": {"exists": True, "md5": off_md5, "sha256": "b" * 64, "size": 123},
                "post": {"file": "icon-0.unity3d", "md5": post_md5, "sha256": post_sha, "size": len(artifact)},
            }
        ],
    }
    (data_dir / "restore-profile.json").write_text(json.dumps(profile), encoding="utf-8")

    stats = verify_output_dir(tmp_path)
    assert stats == {"total_routes": 1, "alias_count": 0, "delta_count": 0, "local_count": 1, "local_bytes": len(artifact)}

    # Flip 1 byte in packaged file -> must fail
    (full_dir / "icon-0.unity3d").write_bytes(b"X" + artifact[1:])
    with pytest.raises(VerificationError, match="MD5 mismatch"):
        verify_output_dir(tmp_path)
