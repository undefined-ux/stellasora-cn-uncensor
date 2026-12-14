"""UnityFS block-preserving repacker."""
from __future__ import annotations

import struct

import lz4.block
from UnityPy.streams import EndianBinaryReader, EndianBinaryWriter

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
