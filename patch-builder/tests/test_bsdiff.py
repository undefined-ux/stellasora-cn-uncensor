from __future__ import annotations

import bz2
import struct
import pytest

from stella_builder.bsdiff import apply_bsdiff4


def test_asset_batches_keep_pairs_and_bound_prefetch():
    from types import SimpleNamespace
    from stella_builder.pipeline import _asset_batches

    def candidate(mib):
        state = SimpleNamespace(latest_entry=SimpleNamespace(size=mib * 1024**2))
        return SimpleNamespace(cn_state=state, foreign_state=state)

    items = [candidate(n) for n in [1] * 9 + [47, 1, 49, 2]]
    batches = list(_asset_batches(items))
    assert [len(group) for group in batches] == [8, 2, 1, 1, 1]
    assert [id(item) for group in batches for item in group] == list(map(id, items))
    assert list(_asset_batches([])) == []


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


def test_addition_wraps_every_byte_pair_across_chunk_boundary():
    old = bytes(range(256)) * 256 + b"\xff\x80\x7f"
    diff = bytes(i // 256 for i in range(65536)) + b"\x01\x80\x7f"
    patch = _make_bsdiff(old, [(len(old), 0, 0)], diff, b"", len(old))
    assert apply_bsdiff4(old, patch) == bytes((a + b) % 256 for a, b in zip(old, diff))


def test_diff_crosses_both_ends_of_old_data():
    patch = _make_bsdiff(b"ab", [(0, 1, -1), (4, 0, 0)], b"\x01" * 4, b"x", 5)
    assert apply_bsdiff4(b"ab", patch) == b"x\x01bc\x01"


@pytest.mark.parametrize("diff,extra", [(b"", b"x"), (b"x", b"")])
def test_truncated_payload_cannot_shrink_output(diff, extra):
    patch = _make_bsdiff(b"a", [(1, 1, 0)], diff, extra, 2)
    with pytest.raises(ValueError):
        apply_bsdiff4(b"a", patch)


def test_rust_path_chain_and_shared_pool(tmp_path):
    import hashlib
    from concurrent.futures import ThreadPoolExecutor
    native = pytest.importorskip("stella_bsmerge")
    base = b"\xffb"
    first = _make_bsdiff(base, [(0, 1, -1), (4, 0, 0)], b"\x01" * 4, b"x", 5)
    middle = apply_bsdiff4(base, first)
    second = _make_bsdiff(middle, [(5, 1, 0)], b"\x80" * 5, b"!", 6)
    expected = apply_bsdiff4(middle, second)
    paths = []
    for i, data in enumerate((base, first, second)):
        path = tmp_path / f"差分 {i}"
        path.write_bytes(data)
        paths.append(str(path))
    assert native.merge(path=paths, threads=1) == expected
    pool = native.Merger(4)
    checks = [hashlib.md5(data).hexdigest() for data in (middle, expected)]
    assert pool.merge_many([]) == []
    jobs = [paths, paths[:2], paths]
    assert pool.merge_many(jobs) == [expected, middle, expected]
    assert pool.merge_many(jobs, [checks, checks[:1], checks]) == [expected, middle, expected]
    with pytest.raises(OSError, match="job 1: patch 1.*MD5"):
        pool.merge_many(jobs, [checks, ["0" * 32], checks])
    with pytest.raises(ValueError):
        pool.merge_many(jobs, [checks])
    with ThreadPoolExecutor(max_workers=4) as workers:
        assert list(workers.map(lambda _: pool.merge(paths, checks), range(8))) == [expected] * 8
    with pytest.raises(OSError, match="patch 1.*MD5"):
        pool.merge(paths, ["0" * 32, checks[1]])
    with pytest.raises(ValueError):
        native.merge(paths, 0)
    with pytest.raises(ValueError):
        native.merge([], 2)
    with pytest.raises(OSError, match="header"):
        pool.merge([paths[0], paths[0]])
    path.write_bytes(_make_bsdiff(middle, [(5, 0, 0)], b"", b"", 5))
    with pytest.raises(OSError, match="truncated"):
        pool.merge(paths)


def test_transfer_stats_after_delta_and_cross_platform_reuse(tmp_path, monkeypatch):
    import hashlib
    from stella_builder.cdn import CdnClient, IndexedFile, RegionSnapshot
    from stella_builder.manifest import ManifestEntry, PatchFileRecord, ResolvedAssetState, parse_manifest

    name = "sample.unity3d"
    delta_name = "p_1_u." + name
    files = {name: b"A", delta_name: _make_bsdiff(b"A", [(1, 0, 0)], b"\x01", b"", 1)}
    index = {n: IndexedFile(n, "folder", hashlib.md5(data).hexdigest()) for n, data in files.items()}
    base = ManifestEntry(name, index[name].checksum, 1)
    latest = ManifestEntry(name, hashlib.md5(b"B").hexdigest(), 1)
    step = PatchFileRecord(1, "U", delta_name, name, index[delta_name].checksum, len(files[delta_name]), latest.md5)
    assets = {name: ResolvedAssetState(name, "PS", base, latest, [step])}
    manifest = parse_manifest(b"")
    cdn = CdnClient(tmp_path)
    monkeypatch.setattr(cdn, "_download", lambda url: files[url.rsplit("/", 1)[1]])
    for platform in ("win", "ios", "ios"):
        snapshot = RegionSnapshot("cn", platform, index, manifest, manifest, assets)
        assert cdn.fetch_latest_asset(snapshot, name) == b"B"
    expected = sum(map(len, files.values()))
    assert cdn.stats.snapshot("win")["download_bytes"] == expected
    assert cdn.stats.snapshot("win")["deltas"] == 1
    ios = cdn.stats.snapshot("ios")
    assert ios["download_bytes"] == ios["deltas"] == 0
    assert ios["cross_platform_bytes"] == ios["saved_bytes"] == expected


def test_batch_handles_cache_hits_duplicates_and_parallel_chains(tmp_path, monkeypatch):
    import hashlib
    from concurrent.futures import ThreadPoolExecutor
    from stella_builder.cdn import CdnClient, IndexedFile, RegionSnapshot
    from stella_builder.manifest import ManifestEntry, PatchFileRecord, ResolvedAssetState, parse_manifest

    pytest.importorskip("stella_bsmerge")
    cdn = CdnClient(tmp_path, merge_threads=2)
    index, states, files = {}, {}, {}
    for name, old, new in [("a", b"A", b"B"), ("b", b"C", b"D")]:
        patch = "p_1_u." + name
        files[name] = old
        files[patch] = _make_bsdiff(old, [(1, 0, 0)], b"\x01", b"", 1)
        for key in (name, patch):
            index[key] = IndexedFile(key, "folder", hashlib.md5(files[key]).hexdigest())
        base = ManifestEntry(name, index[name].checksum, 1)
        target = ManifestEntry(name, hashlib.md5(new).hexdigest(), 1)
        step = PatchFileRecord(1, "U", patch, name, index[patch].checksum, len(files[patch]), target.md5)
        states[name] = ResolvedAssetState(name, "PS", base, target, [step])
    manifest = parse_manifest(b"")
    snap = RegionSnapshot("cn", "ios", index, manifest, manifest, states)
    monkeypatch.setattr(cdn, "_get_bytes", lambda url: files[url.rsplit("/", 1)[1]])
    with ThreadPoolExecutor(2) as pool:
        requests = [(snap, name) for name in ("b", "a", "b")]
        assert cdn.fetch_assets(requests, pool) == [b"D", b"B", b"D"]
        assert cdn.fetch_assets(requests, pool) == [b"D", b"B", b"D"]
    stats = cdn.stats.snapshot("ios")
    assert stats["native_chains"] == 2
    assert stats["native_batches"] == 1
    assert stats["resolved_hits"] == 2
