"""CDN index decoding, manifest chain fetching, and asset reconstruction (win/and/ios)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import re
import threading
import time

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
import httpx

from .bsdiff import apply_bsdiff4
from .manifest import (
    ParsedManifest,
    ResolvedAssetState,
    parse_manifest,
    resolve_manifest_chain,
)

FOLDER_HASH_RE = re.compile(r"^[0-9a-f]{32}$")
INDEX_BLOCK_SIZE = 512 * 1024
CONTENT_RANGE_RE = re.compile(r"^bytes (\d+)-(\d+)/(\d+)$")


@dataclass(frozen=True)
class RegionConfig:
    name: str
    base_url: str
    index_key: str


REGIONS: dict[str, RegionConfig] = {
    "cn": RegionConfig("cn", "https://nova-static.yostar.cn", "Xf&FRcsYm48cJ2A@"),
    "intl": RegionConfig("intl", "https://nova-static.stargazer-games.com", "owGYVDmfHrxi^4pm"),
}

PLATFORMS: dict[str, tuple[str, str, str]] = {
    # platform -> (cdn_code, main_manifest, add_manifest)
    "win": ("win", "ss_win.mani", "ss_win_add.mani"),
    "and": ("and", "ss_and.mani", "ss_and_add.mani"),
    "ios": ("ios", "ss_ios.mani", "ss_ios_add.mani"),
}


@dataclass(frozen=True)
class IndexedFile:
    filename: str
    folder: str
    checksum: str


@dataclass
class RegionSnapshot:
    region: str
    platform: str
    index: dict[str, IndexedFile]
    base_manifest: ParsedManifest
    latest_manifest: ParsedManifest
    assets: dict[str, ResolvedAssetState]
    raw_manifests: dict[str, bytes] = field(default_factory=dict)


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    length = len(buf)
    while pos < length:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
        if shift > 63:
            raise ValueError("Varint overflow in CDN index")
    raise ValueError("Unexpected EOF while reading varint in CDN index")


def _skip_field(buf: bytes, pos: int, wire_type: int) -> int:
    if wire_type == 0:
        _, pos = _read_varint(buf, pos)
        return pos
    if wire_type == 1:
        return pos + 8
    if wire_type == 2:
        length, pos = _read_varint(buf, pos)
        return pos + length
    if wire_type == 5:
        return pos + 4
    raise ValueError(f"Unsupported protobuf wire type: {wire_type}")


def decode_cdn_index(encrypted: bytes, key: str) -> dict[str, IndexedFile]:
    """Decrypt AES-128-CBC + PKCS7 padded protobuf CDN index (`/meta/<plat>.html`)."""
    if len(encrypted) <= 16:
        raise ValueError("Encrypted CDN index is too short")
    iv = encrypted[:16]
    ciphertext = encrypted[16:]
    cipher = Cipher(algorithms.AES(key.encode("utf-8")), modes.CBC(iv))
    decryptor = cipher.decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    plaintext = unpadder.update(padded) + unpadder.finalize()

    out: dict[str, IndexedFile] = {}
    pos = 0
    n = len(plaintext)
    while pos < n:
        tag, pos = _read_varint(plaintext, pos)
        if tag != 10:
            pos = _skip_field(plaintext, pos, tag & 7)
            continue
        length, pos = _read_varint(plaintext, pos)
        end = pos + length
        filename = ""
        checksum = ""
        version = 0
        folder_hash = ""
        while pos < end:
            ftag, pos = _read_varint(plaintext, pos)
            if ftag == 10:
                l, pos = _read_varint(plaintext, pos)
                filename = plaintext[pos : pos + l].decode("utf-8")
                pos += l
            elif ftag == 18:
                l, pos = _read_varint(plaintext, pos)
                checksum = plaintext[pos : pos + l].decode("utf-8").lower()
                pos += l
            elif ftag == 24:
                version, pos = _read_varint(plaintext, pos)
            elif ftag == 34:
                l, pos = _read_varint(plaintext, pos)
                folder_hash = plaintext[pos : pos + l].decode("utf-8").lower()
                pos += l
            else:
                pos = _skip_field(plaintext, pos, ftag & 7)
        if filename and "/" not in filename and version > 0 and FOLDER_HASH_RE.match(folder_hash):
            out[filename] = IndexedFile(filename=filename, folder=f"{version}/{folder_hash}", checksum=checksum)
    return out


def _encode_varint(val: int) -> bytes:
    out = bytearray()
    v = int(val)
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _encode_len_field(field_num: int, data: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(data)) + data


def _encode_varint_field(field_num: int, val: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(val)


def encode_cdn_index(entries: dict[str, IndexedFile], key: str, iv: bytes | None = None) -> bytes:
    """Encode a CDN index mapping back to AES-128-CBC + PKCS7 padded protobuf (`/meta/<plat>.html`)."""
    chunks: list[bytes] = []
    for filename, item in entries.items():
        if "/" not in item.folder:
            continue
        ver_str, folder_hash = item.folder.split("/", 1)
        if not ver_str.isdigit() or not FOLDER_HASH_RE.match(folder_hash):
            continue
        version = int(ver_str)
        if version <= 0:
            continue
        entry_blob = (
            _encode_len_field(1, filename.encode("utf-8"))
            + _encode_len_field(2, item.checksum.lower().encode("utf-8"))
            + _encode_varint_field(3, version)
            + _encode_len_field(4, folder_hash.lower().encode("utf-8"))
        )
        chunks.append(_encode_len_field(1, entry_blob))

    plaintext = b"".join(chunks)
    padder = padding.PKCS7(128).padder()
    padded = padder.update(plaintext) + padder.finalize()
    iv_bytes = iv[:16] if iv is not None else os.urandom(16)
    cipher = Cipher(algorithms.AES(key.encode("utf-8")), modes.CBC(iv_bytes))
    encryptor = cipher.encryptor()
    return iv_bytes + encryptor.update(padded) + encryptor.finalize()


class CdnClient:
    """Thread-safe CDN downloader & patch-chain reconstructor with local content-addressed cache."""

    def __init__(self, cache_dir: Path, timeout: float = 60.0, max_retries: int = 4) -> None:
        self.cache_dir = cache_dir
        self.timeout = timeout
        self.max_retries = max_retries
        self._local = threading.local()

    def _client(self) -> httpx.Client:
        cli = getattr(self._local, "client", None)
        if cli is None:
            cli = httpx.Client(http2=False, timeout=self.timeout, follow_redirects=True)
            self._local.client = cli
        return cli

    def _get_bytes(self, url: str, headers: dict[str, str] | None = None) -> httpx.Response:
        last_err: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            try:
                resp = self._client().get(url, headers=headers)
                resp.raise_for_status()
                return resp
            except Exception as exc:
                last_err = exc
                if attempt == self.max_retries:
                    raise
                time.sleep(min(2.0 * attempt, 6.0))
        assert last_err is not None
        raise last_err

    def _fetch_index_raw(self, region: RegionConfig, plat_code: str) -> bytes:
        url = f"{region.base_url}/meta/{plat_code}.html"
        if region.name != "intl":
            return self._get_bytes(url).content

        # International CDN can stall on single-stream large index transfers; use ranged fetch.
        first = self._get_bytes(url, headers={"Range": f"bytes=0-{INDEX_BLOCK_SIZE - 1}"})
        if first.status_code != 206:
            return first.content
        cr = first.headers.get("Content-Range", "")
        m = CONTENT_RANGE_RE.match(cr)
        if not m:
            return self._get_bytes(url).content
        start, end, total = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if start != 0 or end != min(total, INDEX_BLOCK_SIZE) - 1:
            return self._get_bytes(url).content
        if len(first.content) == total:
            return first.content
        etag = first.headers.get("ETag")
        buf = bytearray(total)
        buf[: len(first.content)] = first.content

        ranges = [(s, min(s + INDEX_BLOCK_SIZE, total) - 1) for s in range(len(first.content), total, INDEX_BLOCK_SIZE)]

        def fetch_part(s: int, e: int) -> tuple[int, bytes]:
            hdrs = {"Range": f"bytes={s}-{e}"}
            if etag:
                hdrs["If-Range"] = etag
            r = self._get_bytes(url, headers=hdrs)
            if r.status_code != 206 or len(r.content) != (e - s + 1):
                raise IOError(f"Unexpected range response for {url} bytes={s}-{e}: HTTP {r.status_code}")
            return s, r.content

        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(fetch_part, s, e) for s, e in ranges]
            for fut in as_completed(futs):
                s, chunk = fut.result()
                buf[s : s + len(chunk)] = chunk
        return bytes(buf)

    def _raw_cache_path(self, region: str, platform: str, filename: str, md5: str) -> Path:
        return self.cache_dir / "raw" / region / platform / f"{filename}.{md5}"

    def _reconstructed_cache_path(self, region: str, platform: str, filename: str, md5: str) -> Path:
        return self.cache_dir / "resolved" / region / platform / f"{filename}.{md5}"

    def fetch_indexed_file(self, region: str, platform: str, entry: IndexedFile) -> bytes:
        cpath = self._raw_cache_path(region, platform, entry.filename, entry.checksum)
        if cpath.is_file():
            data = cpath.read_bytes()
            if hashlib.md5(data).hexdigest() == entry.checksum:
                return data
        cfg = REGIONS[region]
        plat_code = PLATFORMS[platform][0]
        url = f"{cfg.base_url}/res/{plat_code}/{entry.folder}/{entry.filename}"
        data = self._get_bytes(url).content
        actual = hashlib.md5(data).hexdigest()
        if entry.checksum and actual != entry.checksum:
            raise IOError(f"MD5 mismatch downloading {url}: got {actual}, expected {entry.checksum}")
        cpath.parent.mkdir(parents=True, exist_ok=True)
        tmp = cpath.with_suffix(cpath.suffix + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(cpath)
        return data

    def fetch_snapshot(self, region: str, platform: str) -> RegionSnapshot:
        """Fetch CDN index, base manifest, `_add.mani`, and all active `p_1..K_m` patch manifests."""
        if region not in REGIONS:
            raise ValueError(f"Unsupported region: {region}")
        if platform not in PLATFORMS:
            raise ValueError(f"Unsupported platform: {platform}")
        cfg = REGIONS[region]
        plat_code, main_mani_name, add_mani_name = PLATFORMS[platform]

        idx_raw = self._fetch_index_raw(cfg, plat_code)
        index = decode_cdn_index(idx_raw, cfg.index_key)
        if main_mani_name not in index:
            raise IOError(f"CDN index for {region}/{platform} missing {main_mani_name}")

        raw_manifests: dict[str, bytes] = {}
        main_raw = self.fetch_indexed_file(region, platform, index[main_mani_name])
        raw_manifests[main_mani_name] = main_raw
        base_main = parse_manifest(main_raw)
        if add_mani_name in index:
            add_raw = self.fetch_indexed_file(region, platform, index[add_mani_name])
            raw_manifests[add_mani_name] = add_raw
            base_add = parse_manifest(add_raw)
        else:
            base_add = None

        patch_ver = base_main.bin_diff_patch_ver
        patch_manifests: list[tuple[int, ParsedManifest]] = []
        patch_names = [(v, f"p_{v}_m.{main_mani_name}") for v in range(1, patch_ver + 1)]
        existing_patches = [(v, name) for v, name in patch_names if name in index]

        if existing_patches:
            with ThreadPoolExecutor(max_workers=min(8, len(existing_patches))) as pool:
                fut_map = {
                    pool.submit(self.fetch_indexed_file, region, platform, index[name]): (v, name)
                    for v, name in existing_patches
                }
                for fut in as_completed(fut_map):
                    v, name = fut_map[fut]
                    raw = fut.result()
                    raw_manifests[name] = raw
                    patch_manifests.append((v, parse_manifest(raw)))

        latest_manifest, assets = resolve_manifest_chain(base_main, patch_manifests, base_add)
        return RegionSnapshot(
            region=region,
            platform=platform,
            index=index,
            base_manifest=base_main,
            latest_manifest=latest_manifest,
            assets=assets,
            raw_manifests=raw_manifests,
        )

    def fetch_latest_asset(self, snapshot: RegionSnapshot, name: str) -> bytes:
        """
        Fetch and reconstruct the exact latest official bytes for `name` (applying BSDIFF40
        patch chain `U` or downloading latest `N` full file as dictated by the manifest chain).
        """
        state = snapshot.assets.get(name)
        if state is None:
            raise KeyError(f"Asset {name!r} not found in {snapshot.region}/{snapshot.platform} manifest")

        expected_md5 = state.latest_entry.md5
        expected_size = state.latest_entry.size
        cpath = self._reconstructed_cache_path(snapshot.region, snapshot.platform, name, expected_md5)
        if cpath.is_file():
            data = cpath.read_bytes()
            if len(data) == expected_size and hashlib.md5(data).hexdigest() == expected_md5:
                return data

        steps = state.patch_steps
        if steps and steps[0].op == "N":
            cur = self.fetch_indexed_file(snapshot.region, snapshot.platform, snapshot.index[steps[0].patch_filename])
            step_iter = steps[1:]
        else:
            if name not in snapshot.index:
                raise KeyError(f"Base asset {name!r} missing from CDN index {snapshot.region}/{snapshot.platform}")
            cur = self.fetch_indexed_file(snapshot.region, snapshot.platform, snapshot.index[name])
            step_iter = steps

        for st in step_iter:
            if st.op == "U":
                patch_entry = snapshot.index.get(st.patch_filename)
                if patch_entry is None:
                    raise KeyError(f"Patch file {st.patch_filename!r} missing from CDN index")
                patch_bytes = self.fetch_indexed_file(snapshot.region, snapshot.platform, patch_entry)
                cur = apply_bsdiff4(cur, patch_bytes)
                got_md5 = hashlib.md5(cur).hexdigest()
                if st.target_md5 and got_md5 != st.target_md5:
                    raise IOError(
                        f"MD5 mismatch after applying {st.patch_filename} to {name}: "
                        f"got {got_md5}, expected {st.target_md5}"
                    )
            elif st.op == "N":
                patch_entry = snapshot.index[st.patch_filename]
                cur = self.fetch_indexed_file(snapshot.region, snapshot.platform, patch_entry)
            elif st.op == "D":
                raise IOError(f"Asset {name!r} was deleted in patch {st.patch_version}")

        final_md5 = hashlib.md5(cur).hexdigest()
        if len(cur) != expected_size or final_md5 != expected_md5:
            raise IOError(
                f"Reconstructed {snapshot.region}/{snapshot.platform}/{name} mismatch: "
                f"size={len(cur)} (expected {expected_size}), md5={final_md5} (expected {expected_md5})"
            )

        cpath.parent.mkdir(parents=True, exist_ok=True)
        tmp = cpath.with_suffix(cpath.suffix + ".tmp")
        tmp.write_bytes(cur)
        tmp.replace(cpath)
        return cur
