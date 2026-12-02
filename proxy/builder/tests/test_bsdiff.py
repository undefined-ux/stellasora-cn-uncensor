from __future__ import annotations

import bz2
import struct
import pytest

from stella_builder.bsdiff import apply_bsdiff4


def _encode_offtin(val: int) -> bytes:
    if val < 0:
        return struct.pack("<Q", (-val) | (1 << 63))
    return struct.pack("<Q", val)


def _make_bsdiff(old: bytes, ctrl_tuples: list[tuple[int, int, int]], diff_bytes: bytes, extra_bytes: bytes, new_size: int) -> bytes:
    ctrl_raw = b"".join(_encode_offtin(a) + _encode_offtin(c) + _encode_offtin(s) for a, c, s in ctrl_tuples)
    c_bz = bz2.compress(ctrl_raw)
    d_bz = bz2.compress(diff_bytes)
    e_bz = bz2.compress(extra_bytes)
    header = b"BSDIFF40" + _encode_offtin(len(c_bz)) + _encode_offtin(len(d_bz)) + _encode_offtin(new_size)
    return header + c_bz + d_bz + e_bz


def test_bsdiff4_add_copy_seek_and_zero_fastpath() -> None:
    old = b"AAAABBBBCCCCDDDD"
    # Step 1: copy 4 identical bytes (all-zero diff fast path) -> "AAAA", add 2 extra bytes "XX", seek +4 (skip "BBBB")
    # Step 2: diff 4 bytes against "CCCC" (+1 each -> "DDDD"), copy 0, seek -8 (back to "BBBB")
    # Step 3: copy 4 identical bytes against "BBBB" -> "BBBB"
    ctrl = [
        (4, 2, 4),
        (4, 0, -8),
        (4, 0, 0),
    ]
    diff = b"\x00\x00\x00\x00" + b"\x01\x01\x01\x01" + b"\x00\x00\x00\x00"
    extra = b"XX"
    patch = _make_bsdiff(old, ctrl, diff, extra, new_size=14)
    assert apply_bsdiff4(old, patch) == b"AAAAXXDDDDBBBB"


def test_bsdiff4_rejects_invalid_header() -> None:
    with pytest.raises(ValueError, match="Invalid BSDIFF40"):
        apply_bsdiff4(b"abc", b"NOTAPATCH")
