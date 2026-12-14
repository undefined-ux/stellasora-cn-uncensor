"""Pure-Python BSDIFF40 binary patch applicator (no external native binary required)."""
from __future__ import annotations

import bz2
import struct


_CHUNK = 64 * 1024
_LOW_BITS = int.from_bytes(b"\x7f" * _CHUNK, "little")
_HIGH_BITS = int.from_bytes(b"\x80" * _CHUNK, "little")
_CONTROL = struct.Struct("<qqQ")


def _add_bytes(out: bytearray, offset: int, old: memoryview, diff: memoryview) -> None:
    """Add independent uint8 lanes using Python's native arbitrary-precision arithmetic."""
    for start in range(0, len(old), _CHUNK):
        end = min(start + _CHUNK, len(old))
        a = int.from_bytes(old[start:end], "little")
        b = int.from_bytes(diff[start:end], "little")
        # Low seven bits sum to at most 254, so no carry can reach the next byte.
        # XOR restores the two high bits modulo 256, including the low sum's carry.
        low = (a & _LOW_BITS) + (b & _LOW_BITS)
        high = (a ^ b) & _HIGH_BITS
        out[offset + start:offset + end] = (low ^ high).to_bytes(end - start, "little")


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
    diff_bytes = bz2.decompress(patch[ctrl_end:diff_end])
    diff_block = memoryview(diff_bytes)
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
        # Lengths must be nonnegative. Only seek uses BSDIFF's sign-magnitude encoding.
        add_len, copy_len, seek_len = _CONTROL.unpack_from(ctrl_block, ctrl_pos)
        if seek_len >= 1 << 63:
            seek_len = (1 << 63) - seek_len
        ctrl_pos += 24

        if add_len < 0 or copy_len < 0 or new_pos + add_len > new_size:
            raise ValueError("Corrupt BSDIFF40 control tuple")

        if add_len:
            if diff_pos + add_len > len(diff_block):
                raise ValueError("Truncated BSDIFF40 diff block")
            # BSDIFF treats bytes outside the old file as zero.
            first, last = 0, add_len
            if old_pos < 0 or old_pos + add_len > old_len:
                first = max(0, -old_pos)
                last = min(add_len, old_len - old_pos)
                new[new_pos:new_pos + add_len] = diff_block[diff_pos:diff_pos + add_len]
            if first < last:
                src = old_mv[old_pos + first:old_pos + last]
                start, end = diff_pos + first, diff_pos + last
                if diff_bytes.count(0, start, end) == last - first:
                    new[new_pos + first:new_pos + last] = src
                else:
                    _add_bytes(new, new_pos + first, src, diff_block[start:end])
            diff_pos += add_len
            new_pos += add_len
            old_pos += add_len

        if copy_len:
            if new_pos + copy_len > new_size or extra_pos + copy_len > len(extra_block):
                raise ValueError("Corrupt BSDIFF40 extra copy length")
            new[new_pos : new_pos + copy_len] = extra_block[extra_pos : extra_pos + copy_len]
            extra_pos += copy_len
            new_pos += copy_len

        old_pos += seek_len

    return bytes(new)
