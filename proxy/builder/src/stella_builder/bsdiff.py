"""Pure-Python BSDIFF40 binary patch applicator (no external native binary required)."""
from __future__ import annotations

import bz2
import struct


def _offtin(buf: bytes | memoryview) -> int:
    val = struct.unpack("<Q", buf)[0]
    if val & (1 << 63):
        return -(val & ((1 << 63) - 1))
    return val


def apply_bsdiff4(old: bytes, patch: bytes) -> bytes:
    """Apply a standard BSDIFF40 patch to `old` bytes and return the patched bytes."""
    if len(patch) < 32 or patch[:8] != b"BSDIFF40":
        raise ValueError("Invalid BSDIFF40 patch header")

    ctrl_len = _offtin(patch[8:16])
    diff_len = _offtin(patch[16:24])
    new_size = _offtin(patch[24:32])
    if ctrl_len < 0 or diff_len < 0 or new_size < 0:
        raise ValueError(f"Corrupt BSDIFF40 header lengths: ctrl={ctrl_len}, diff={diff_len}, new={new_size}")

    ctrl_end = 32 + ctrl_len
    diff_end = ctrl_end + diff_len
    if diff_end > len(patch):
        raise ValueError("Truncated BSDIFF40 patch")

    ctrl_block = memoryview(bz2.decompress(patch[32:ctrl_end]))
    diff_block = memoryview(bz2.decompress(patch[ctrl_end:diff_end]))
    extra_block = memoryview(bz2.decompress(patch[diff_end:]))

    old_mv = memoryview(old)
    old_len = len(old_mv)
    new = bytearray(new_size)

    old_pos = 0
    new_pos = 0
    diff_pos = 0
    extra_pos = 0
    ctrl_pos = 0
    ctrl_total = len(ctrl_block)

    while new_pos < new_size:
        if ctrl_pos + 24 > ctrl_total:
            raise ValueError("Truncated BSDIFF40 control block")
        add_len = _offtin(ctrl_block[ctrl_pos : ctrl_pos + 8])
        copy_len = _offtin(ctrl_block[ctrl_pos + 8 : ctrl_pos + 16])
        seek_len = _offtin(ctrl_block[ctrl_pos + 16 : ctrl_pos + 24])
        ctrl_pos += 24

        if add_len < 0 or copy_len < 0 or new_pos + add_len > new_size:
            raise ValueError("Corrupt BSDIFF40 control tuple")

        if add_len:
            diff_slice = diff_block[diff_pos : diff_pos + add_len]
            diff_pos += add_len
            if old_pos >= 0 and old_pos + add_len <= old_len:
                old_slice = old_mv[old_pos : old_pos + add_len]
                # Fast path: in UnityFS patches, large regions are often identical (all-zero diff)
                if not any(diff_slice):
                    new[new_pos : new_pos + add_len] = old_slice
                else:
                    new[new_pos : new_pos + add_len] = bytes(
                        (a + b) & 0xFF for a, b in zip(old_slice, diff_slice)
                    )
            else:
                for i in range(add_len):
                    op = old_pos + i
                    ob = old_mv[op] if 0 <= op < old_len else 0
                    new[new_pos + i] = (diff_slice[i] + ob) & 0xFF
            new_pos += add_len
            old_pos += add_len

        if copy_len:
            if new_pos + copy_len > new_size:
                raise ValueError("Corrupt BSDIFF40 extra copy length")
            new[new_pos : new_pos + copy_len] = extra_block[extra_pos : extra_pos + copy_len]
            extra_pos += copy_len
            new_pos += copy_len

        old_pos += seek_len

    return bytes(new)
