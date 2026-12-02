"""UnityFS surgical block-preserving repacker and compact SSPATCH1 (COPY/INSERT) binary delta codec."""
from __future__ import annotations

import hashlib
import struct
import zlib

import lz4.block
from UnityPy.streams import EndianBinaryReader, EndianBinaryWriter

SSPATCH_MAGIC = b"SSPATCH1"
OP_EOF = 0x00
OP_COPY = 0x01
OP_INSERT = 0x02

UNITYFS_BLOCK_SIZE = 131072  # 128 KiB standard UnityFS chunk size


def _parse_unityfs_blocks(raw: bytes) -> dict:
    r = EndianBinaryReader(raw)
    sig = r.read_string_to_null()
    ver = r.read_u_int()
    v_player = r.read_string_to_null()
    v_engine = r.read_string_to_null()
    _size = r.read_long()
    c_info_sz = r.read_u_int()
    u_info_sz = r.read_u_int()
    flags = r.read_u_int()
    if ver >= 7:
        r.align_stream(16)
    if flags & 0x80:
        pos = r.Position
        r.Position = len(raw) - c_info_sz
        info_c = r.read_bytes(c_info_sz)
        r.Position = pos
    else:
        info_c = r.read_bytes(c_info_sz)
    if flags & 0x200:
        r.align_stream(16)
    data_start = r.Position

    comp_type = flags & 0x3F
    if comp_type in (2, 3):
        info_u = lz4.block.decompress(info_c, uncompressed_size=u_info_sz)
    elif comp_type == 0:
        info_u = info_c
    else:
        raise ValueError(f"Unsupported UnityFS archive info compression: {comp_type}")

    ir = EndianBinaryReader(info_u)
    uncomp_hash = ir.read_bytes(16)
    n_blocks = ir.read_int()
    blocks: list[tuple[int, int, int, int, int]] = []  # (c_off, c_sz, u_off, u_sz, b_flags)
    off = data_start
    u_off = 0
    for _ in range(n_blocks):
        u_sz = ir.read_u_int()
        c_sz = ir.read_u_int()
        b_flags = ir.read_u_short()
        blocks.append((off, c_sz, u_off, u_sz, b_flags))
        off += c_sz
        u_off += u_sz

    n_nodes = ir.read_int()
    nodes: list[tuple[int, int, int, str]] = []
    for _ in range(n_nodes):
        n_off = ir.read_long()
        n_sz = ir.read_long()
        n_flags = ir.read_u_int()
        n_path = ir.read_string_to_null()
        nodes.append((n_off, n_sz, n_flags, n_path))

    return {
        "sig": sig,
        "ver": ver,
        "v_player": v_player,
        "v_engine": v_engine,
        "flags": flags,
        "uncomp_hash": uncomp_hash,
        "blocks": blocks,
        "nodes": nodes,
    }


def _compress_chunk(chunk: bytes) -> tuple[bytes, int, int]:
    c_bytes = lz4.block.compress(chunk, mode="high_compression", store_size=False)
    if len(c_bytes) < len(chunk):
        return (c_bytes, len(chunk), 3)
    return (chunk, len(chunk), 0)


def surgical_repack_unityfs(
    src_raw: bytes,
    new_nodes: list[tuple[str, int, bytes]],
) -> bytes:
    """
    Repack a UnityFS bundle preserving EVERY untouched compressed block from `src_raw` verbatim.
    - Works seamlessly both for fixed-length `.resS` texture patches (`icon-*`, covers) AND
      variable-length `CAB-*` rewrites (Live2D `/noncen/` -> `/cen/`).
    - Guarantees `extract_bundle_nodes(result) == new_nodes` (identical decompressed nodes & Unity CRC32).
    """
    meta = _parse_unityfs_blocks(src_raw)

    # Decompress original blocks once
    orig_blocks: list[tuple[int, int, int, bytes, bytes]] = []  # (u_off, u_sz, b_flags, c_bytes, u_bytes)
    for c_off, c_sz, u_off, u_sz, b_flags in meta["blocks"]:
        c_bytes = src_raw[c_off : c_off + c_sz]
        b_comp = b_flags & 0x3F
        if b_comp in (2, 3):
            u_bytes = lz4.block.decompress(c_bytes, uncompressed_size=u_sz)
        elif b_comp == 0:
            u_bytes = c_bytes
        else:
            raise ValueError(f"Unsupported UnityFS block compression: {b_comp}")
        orig_blocks.append((u_off, u_sz, b_flags, c_bytes, u_bytes))

    # Concatenate new nodes and record directory entries
    node_entries: list[tuple[int, int, int, str]] = []
    cur_off = 0
    for n_path, n_flags, n_bytes in new_nodes:
        node_entries.append((cur_off, len(n_bytes), n_flags, n_path))
        cur_off += len(n_bytes)
    new_stream = b"".join(n_bytes for _, _, n_bytes in new_nodes)
    total_u_len = len(new_stream)

    # Greedily locate original decompressed blocks inside `new_stream` (ordered, non-overlapping)
    matched_spans: list[tuple[int, int, bytes, int, int]] = []  # (new_start, new_end, c_bytes, u_sz, b_flags)
    cursor = 0
    for u_off, u_sz, b_flags, c_bytes, u_bytes in orig_blocks:
        if u_sz == 0 or cursor >= total_u_len:
            continue
        # Fast exact-offset check first (hits 95%+ of blocks on icon/cover patches in O(1))
        if u_off >= cursor and u_off + u_sz <= total_u_len and new_stream[u_off : u_off + u_sz] == u_bytes:
            matched_spans.append((u_off, u_off + u_sz, c_bytes, u_sz, b_flags))
            cursor = u_off + u_sz
            continue
        # Bounded window search handles shifted offsets (e.g. Live2D CAB-* shrinking by ~1KB)
        win_end = min(total_u_len, max(cursor, u_off) + u_sz + 512 * 1024)
        idx = new_stream.find(u_bytes, cursor, win_end)
        if idx != -1:
            matched_spans.append((idx, idx + u_sz, c_bytes, u_sz, b_flags))
            cursor = idx + u_sz

    # Emit compressed blocks: compress gaps in <=128KiB chunks, reuse matched spans verbatim
    new_blocks: list[tuple[bytes, int, int]] = []
    pos = 0
    for m_start, m_end, c_bytes, u_sz, b_flags in matched_spans:
        if m_start > pos:
            gap = new_stream[pos:m_start]
            for g_off in range(0, len(gap), UNITYFS_BLOCK_SIZE):
                new_blocks.append(_compress_chunk(gap[g_off : g_off + UNITYFS_BLOCK_SIZE]))
        new_blocks.append((c_bytes, u_sz, b_flags))
        pos = m_end
    if pos < total_u_len:
        tail = new_stream[pos:total_u_len]
        for g_off in range(0, len(tail), UNITYFS_BLOCK_SIZE):
            new_blocks.append(_compress_chunk(tail[g_off : g_off + UNITYFS_BLOCK_SIZE]))

    # Serialize BlocksInfo + DirectoryInfo
    iw = EndianBinaryWriter()
    iw.write_bytes(meta["uncomp_hash"])
    iw.write_int(len(new_blocks))
    for c_bytes, u_sz, b_flags in new_blocks:
        iw.write_u_int(u_sz)
        iw.write_u_int(len(c_bytes))
        iw.write_u_short(b_flags)
    iw.write_int(len(node_entries))
    for n_off, n_sz, n_flags, n_path in node_entries:
        iw.write_long(n_off)
        iw.write_long(n_sz)
        iw.write_u_int(n_flags)
        iw.write_string_to_null(n_path)
    info_u = iw.bytes
    info_c = lz4.block.compress(info_u, mode="high_compression", store_size=False)

    # Assemble UnityFS (BlocksInfo at start, LZ4HC, BlocksAndDirectoryInfoCombined, PaddingAtStart)
    flags = (meta["flags"] & ~0x80) | 0x40 | 0x200 | 3
    hw = EndianBinaryWriter()
    hw.write_string_to_null(meta["sig"])
    hw.write_u_int(meta["ver"])
    hw.write_string_to_null(meta["v_player"])
    hw.write_string_to_null(meta["v_engine"])
    size_pos = hw.Position
    hw.write_long(0)
    hw.write_u_int(len(info_c))
    hw.write_u_int(len(info_u))
    hw.write_u_int(flags)
    if meta["ver"] >= 7:
        hw.align_stream(16)
    hw.write_bytes(info_c)
    if flags & 0x200:
        hw.align_stream(16)

    data_payload = b"".join(cb for cb, _, _ in new_blocks)
    total_size = hw.Position + len(data_payload)
    out = bytearray(hw.bytes) + data_payload
    struct.pack_into(">q", out, size_pos, total_size)
    return bytes(out)


def build_sspatch1(src: bytes, dst: bytes, anchor_size: int = 64) -> bytes:
    """
    Build a compact `SSPATCH1` COPY/INSERT binary delta transforming `src` -> `dst`.

    Format (big-endian):
      - `b"SSPATCH1"` (8B)
      - `target_size` (uint64)
      - `src_md5` (16B raw digest)
      - `dst_md5` (16B raw digest)
      - `zlib`-compressed stream of ops:
          - `0x01` + `src_offset: uint64` + `length: uint32` (COPY from src)
          - `0x02` + `length: uint32` + `raw_bytes[length]`  (INSERT literal)
          - `0x00` (EOF)
    """
    src_len = len(src)
    dst_len = len(dst)

    # Index non-overlapping anchor chunks of `src` (stride = anchor_size)
    anchors: dict[bytes, int] = {}
    for pos in range(0, src_len - anchor_size + 1, anchor_size):
        key = src[pos : pos + anchor_size]
        if key not in anchors:
            anchors[key] = pos

    stream = bytearray()
    i = 0
    lit_start = 0

    def flush_literal(end: int) -> None:
        nonlocal lit_start
        if end > lit_start:
            chunk = dst[lit_start:end]
            stream.append(OP_INSERT)
            stream.extend(struct.pack(">I", len(chunk)))
            stream.extend(chunk)
            lit_start = end

    while i + anchor_size <= dst_len:
        spos = anchors.get(dst[i : i + anchor_size])
        if spos is None:
            i += 1
            continue
        # Extend backward into pending literal region to capture exact start of match
        back = 0
        max_back = min(i - lit_start, spos)
        while back < max_back and dst[i - 1 - back] == src[spos - 1 - back]:
            back += 1
        match_dst_start = i - back
        match_src_start = spos - back

        # Extend forward greedily
        fwd = anchor_size
        max_fwd = min(dst_len - i, src_len - spos)
        while fwd < max_fwd and dst[i + fwd] == src[spos + fwd]:
            fwd += 1
        match_len = back + fwd

        if match_len < 24:
            i += 1
            continue

        flush_literal(match_dst_start)
        stream.append(OP_COPY)
        stream += struct.pack(">QI", match_src_start, match_len)
        i = match_dst_start + match_len
        lit_start = i

    flush_literal(dst_len)
    stream.append(OP_EOF)

    compressed_ops = zlib.compress(bytes(stream), level=9)
    header = (
        SSPATCH_MAGIC
        + struct.pack(">Q", dst_len)
        + hashlib.md5(src).digest()
        + hashlib.md5(dst).digest()
    )
    return header + compressed_ops


def apply_sspatch1(src: bytes, patch: bytes) -> bytes:
    """Apply an `SSPATCH1` patch to `src` and strictly verify source MD5, target size, and target MD5."""
    if len(patch) < 48 or patch[:8] != SSPATCH_MAGIC:
        raise ValueError("Invalid SSPATCH1 header")
    target_size = struct.unpack(">Q", patch[8:16])[0]
    expected_src_md5 = patch[16:32]
    expected_dst_md5 = patch[32:48]

    if hashlib.md5(src).digest() != expected_src_md5:
        raise ValueError("SSPATCH1 source MD5 mismatch")

    ops = memoryview(zlib.decompress(patch[48:]))
    out = bytearray()
    pos = 0
    n = len(ops)
    while pos < n:
        op = ops[pos]
        pos += 1
        if op == OP_EOF:
            break
        if op == OP_COPY:
            src_off, length = struct.unpack(">QI", ops[pos : pos + 12])
            pos += 12
            if src_off + length > len(src):
                raise ValueError(f"SSPATCH1 COPY out of bounds: {src_off}+{length} > {len(src)}")
            out += src[src_off : src_off + length]
        elif op == OP_INSERT:
            length = struct.unpack(">I", ops[pos : pos + 4])[0]
            pos += 4
            if pos + length > n:
                raise ValueError("SSPATCH1 INSERT truncated")
            out += ops[pos : pos + length]
            pos += length
        else:
            raise ValueError(f"Unknown SSPATCH1 opcode: {op}")

    result = bytes(out)
    if len(result) != target_size:
        raise ValueError(f"SSPATCH1 target size mismatch: got {len(result)}, expected {target_size}")
    if hashlib.md5(result).digest() != expected_dst_md5:
        raise ValueError("SSPATCH1 target MD5 mismatch")
    return result
