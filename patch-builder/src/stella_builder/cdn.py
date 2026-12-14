"""CDN index decoding, manifest chain fetching, and asset reconstruction (win/and/ios)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from dataclasses import dataclass, field
import hashlib
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory
import threading
import time

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
import httpx

from .bsdiff import apply_bsdiff4
from .metrics import TransferStats, source_size
from .progress import progress
from .manifest import (
    ParsedManifest,
    ResolvedAssetState,
    parse_manifest,
    resolve_manifest_chain,
)

try:
    from stella_bsmerge import Merger
except ModuleNotFoundError as exc:
    if exc.name != "stella_bsmerge":
        raise
    Merger = None

logger = logging.getLogger(__name__)

FOLDER_HASH_RE = re.compile(r"^[0-9a-f]{32}$")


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


def _report(region: str, platform: str, message: str) -> None:
    line = f"[{region}/{platform}] {message}"
    progress(line)
    logger.info(line)


@dataclass
class _MergeJob:
    snapshot: RegionSnapshot
    name: str
    paths: list[str]
    checks: list[str]


class CdnClient:
    """Thread-safe CDN downloader & patch-chain reconstructor with local content-addressed cache."""

    def __init__(self, cache_dir: Path, timeout: float = 60.0, max_retries: int = 4,
                 *, merge_threads: int = 1) -> None:
        self.cache_dir = cache_dir
        self.timeout = timeout
        self.max_retries = max_retries
        self._local = threading.local()
        self._aria2 = shutil.which("aria2c")
        self.stats = TransferStats()
        self.merger = Merger(merge_threads) if hasattr(Merger, "merge_many") else None
        # Reconstruction can request raw files. Separate lock pools avoid nested lock cycles.
        self._downloads = [threading.Lock() for _ in range(256)]
        self._reconstructions = {}
        self._lock_table = threading.Lock()

    def _client(self) -> httpx.Client:
        cli = getattr(self._local, "client", None)
        if cli is None:
            cli = httpx.Client(http2=False, timeout=self.timeout, follow_redirects=True)
            self._local.client = cli
        return cli

    def _get_bytes(self, url: str) -> bytes:
        last_err: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            try:
                resp = self._client().get(url)
                resp.raise_for_status()
                return resp.content
            except Exception as exc:
                last_err = exc
                if attempt == self.max_retries:
                    raise
                delay = min(2.0 * attempt, 6.0)
                logger.warning("GET %s failed (%d/%d): %r, retrying in %.0fs",
                               url, attempt, self.max_retries, exc, delay)
                time.sleep(delay)
        assert last_err is not None
        raise last_err

    def _download(self, url: str) -> bytes:
        """Delegate segmentation and retries to aria2 when available."""
        if not self._aria2:
            return self._get_bytes(url)

        with TemporaryDirectory(prefix="stella-download-") as folder:
            subprocess.run(
                [
                    self._aria2, "--no-conf=true", "--file-allocation=none",
                    "--split=4", "--max-connection-per-server=4", "--min-split-size=2M",
                    f"--timeout={max(1, int(self.timeout))}", f"--max-tries={self.max_retries}",
                    "--retry-wait=2", "--summary-interval=30", "--console-log-level=warn",
                    "--download-result=hide", f"--dir={folder}", "--out=payload", url,
                ],
                check=True,
            )
            return (Path(folder) / "payload").read_bytes()

    def _object_path(self, digest: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{32}", digest):
            raise ValueError(f"Invalid CDN MD5: {digest!r}")
        return self.cache_dir / "objects" / digest[:2] / digest

    def _cached(self, digest: str, legacy: Path) -> bytes | None:
        path = self._object_path(digest)
        for candidate in (path, legacy):
            if candidate.is_file():
                data = candidate.read_bytes()
                if hashlib.md5(data).hexdigest() == digest:
                    if candidate == legacy and not path.exists():
                        path.parent.mkdir(parents=True, exist_ok=True)
                        try:
                            path.hardlink_to(legacy)
                        except OSError:
                            self._store(digest, data)
                    return data
        return None

    def _store(self, digest: str, data: bytes) -> None:
        path = self._object_path(digest)
        path.parent.mkdir(parents=True, exist_ok=True)
        stream = NamedTemporaryFile(dir=path.parent, delete=False)
        tmp = Path(stream.name)
        try:
            with stream:
                stream.write(data)
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)

    def fetch_indexed_file(self, region: str, platform: str, entry: IndexedFile) -> bytes:
        if not entry.checksum:
            return self._fetch_uncached(region, platform, entry)
        with self._downloads[hash(entry.checksum) % len(self._downloads)]:
            legacy = self.cache_dir / "raw" / region / platform / f"{entry.filename}.{entry.checksum}"
            data = self._cached(entry.checksum, legacy)
            hit = data is not None
            if data is None:
                data = self._fetch_uncached(region, platform, entry)
                self._store(entry.checksum, data)
            self.stats.lookup(platform, "raw", entry.checksum, hit, len(data))
            return data

    def _fetch_uncached(self, region: str, platform: str, entry: IndexedFile) -> bytes:
        cfg = REGIONS[region]
        plat_code = PLATFORMS[platform][0]
        url = f"{cfg.base_url}/res/{plat_code}/{entry.folder}/{entry.filename}"
        start = time.perf_counter()
        data = self._download(url) if entry.filename.endswith(".unity3d") else self._get_bytes(url)
        self.stats.download(platform, len(data), time.perf_counter() - start)
        actual = hashlib.md5(data).hexdigest()
        if entry.checksum and actual != entry.checksum:
            raise IOError(f"MD5 mismatch downloading {url}: got {actual}, expected {entry.checksum}")
        return data

    def _fetch_base(self, region: str, platform: str) -> tuple[dict[str, IndexedFile], ParsedManifest]:
        if region not in REGIONS:
            raise ValueError(f"Unsupported region: {region}")
        if platform not in PLATFORMS:
            raise ValueError(f"Unsupported platform: {platform}")
        cfg = REGIONS[region]
        plat_code, main_mani_name, _ = PLATFORMS[platform]

        url = f"{cfg.base_url}/meta/{plat_code}.html"
        _report(region, platform, f"Fetching CDN index via {'aria2c' if self._aria2 else 'httpx'} from {url}")
        start = time.perf_counter()
        idx_raw = self._download(url)
        self.stats.download(platform, len(idx_raw), time.perf_counter() - start)
        _report(region, platform, f"Decoding index ({len(idx_raw)} bytes) and loading {main_mani_name}")
        index = decode_cdn_index(idx_raw, cfg.index_key)
        if main_mani_name not in index:
            raise IOError(f"CDN index for {region}/{platform} missing {main_mani_name}")

        main_raw = self.fetch_indexed_file(region, platform, index[main_mani_name])
        return index, parse_manifest(main_raw)

    def fetch_res_version(self, region: str, platform: str) -> str:
        """Patch manifests are full snapshots. Only the last active one determines RES_VER."""
        index, base = self._fetch_base(region, platform)
        main = PLATFORMS[platform][1]
        for version in range(base.bin_diff_patch_ver, 0, -1):
            name = f"p_{version}_m.{main}"
            if name in index:
                progress(f"[{region}/{platform}] Checking version in {name}")
                return parse_manifest(self.fetch_indexed_file(region, platform, index[name])).res_ver
        return base.res_ver

    def fetch_snapshot(self, region: str, platform: str) -> RegionSnapshot:
        """Fetch complete metadata and resolve asset chains for a build."""
        index, base_main = self._fetch_base(region, platform)
        _, main_mani_name, add_mani_name = PLATFORMS[platform]
        raw_manifests = {main_mani_name: base_main.raw_bytes}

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
            _report(region, platform, f"Loading {len(existing_patches)} patch manifests")
            with ThreadPoolExecutor(max_workers=min(8, len(existing_patches))) as pool:
                fut_map = {
                    pool.submit(self.fetch_indexed_file, region, platform, index[name]): (v, name)
                    for v, name in existing_patches
                }
                for done, fut in enumerate(as_completed(fut_map), 1):
                    v, name = fut_map[fut]
                    raw = fut.result()
                    progress(f"[{region}/{platform}] Parsing manifest {done}/{len(fut_map)} {name}")
                    raw_manifests[name] = raw
                    patch_manifests.append((v, parse_manifest(raw)))

        _report(region, platform, "Resolving manifest chain")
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
        return self.fetch_assets([(snapshot, name)])[0]

    def fetch_assets(self, requests: list[tuple[RegionSnapshot, str]],
                     downloads: ThreadPoolExecutor | None = None) -> list[bytes]:
        """Prepare cached files in parallel, then hand independent chains to Rayon together."""
        # Lock only matching content, in a global order across concurrent platform batches.
        digests = [snap.assets[name].latest_entry.md5 for snap, name in requests]
        unique = dict(zip(digests, requests))
        with self._lock_table:
            guards = [self._reconstructions.setdefault(d, threading.Lock()) for d in sorted(unique)]
        with ExitStack() as locks:
            for guard in guards:
                locks.enter_context(guard)
            if downloads is None:
                prepared = [self._prepare(*req) for req in unique.values()]
            else:
                futures = [downloads.submit(self._prepare_with_progress, *req) for req in unique.values()]
                prepared = [future.result() for future in futures]

            tasks = [item for item in prepared if isinstance(item, _MergeJob)]
            by_digest = {d: data for d, data in zip(unique, prepared) if isinstance(data, bytes)}
            if tasks:
                platform = tasks[0].snapshot.platform
                progress(f"[{platform}] Rust merging {len(tasks)} chains: " +
                         ", ".join(f"{job.snapshot.region}/{job.name}" for job in tasks))
                start = time.perf_counter()
                try:
                    merged = self.merger.merge_many([job.paths for job in tasks], [job.checks for job in tasks])
                except OSError as exc:
                    names = [f"{job.snapshot.region}/{job.name}" for job in tasks]
                    raise IOError(f"BSDIFF failed for {platform} {names}: {exc}") from exc
                self.stats.delta(platform, time.perf_counter() - start,
                                 sum(len(job.checks) for job in tasks), chains=len(tasks))
                for job, data in zip(tasks, merged, strict=True):
                    self._validate_and_store(job.snapshot, job.name, data, True)
                    by_digest[job.snapshot.assets[job.name].latest_entry.md5] = data
            for (snap, name), digest in zip(requests, digests):
                if len(by_digest[digest]) != snap.assets[name].latest_entry.size:
                    raise IOError(f"Size mismatch for {snap.region}/{snap.platform}/{name}")
            return [by_digest[d] for d in digests]

    def _prepare_with_progress(self, snapshot: RegionSnapshot, name: str) -> bytes | _MergeJob:
        try:
            progress(f"[{snapshot.platform}/{snapshot.region}] Fetching {name}")
            return self._prepare(snapshot, name)
        finally:
            progress(None)

    def _prepare(self, snapshot: RegionSnapshot, name: str) -> bytes | _MergeJob:
        state = snapshot.assets[name]
        digest = state.latest_entry.md5
        legacy = self.cache_dir / "resolved" / snapshot.region / snapshot.platform / f"{name}.{digest}"
        data = self._cached(digest, legacy)
        hit = data is not None and len(data) == state.latest_entry.size
        self.stats.lookup(snapshot.platform, "resolved", digest, hit, source_size(state))
        if hit:
            return data
        steps = state.patch_steps
        if steps and steps[0].op == "N":
            base = snapshot.index[steps[0].patch_filename]
            step_iter = steps[1:]
        else:
            base = snapshot.index[name]
            step_iter = steps

        if (self.merger and step_iter and base.checksum
                and all(st.op == "U" and snapshot.index[st.patch_filename].checksum for st in step_iter)):
            entries = [base, *(snapshot.index[st.patch_filename] for st in step_iter)]
            paths = []
            for entry in entries:
                self.fetch_indexed_file(snapshot.region, snapshot.platform, entry)
                paths.append(str(self._object_path(entry.checksum)))
            return _MergeJob(snapshot, name, paths, [st.target_md5 or "" for st in step_iter])

        cur = self.fetch_indexed_file(snapshot.region, snapshot.platform, base)

        for st in step_iter:
            if st.op == "U":
                patch_entry = snapshot.index.get(st.patch_filename)
                if patch_entry is None:
                    raise KeyError(f"Patch file {st.patch_filename!r} missing from CDN index")
                patch_bytes = self.fetch_indexed_file(snapshot.region, snapshot.platform, patch_entry)
                start = time.perf_counter()
                cur = apply_bsdiff4(cur, patch_bytes)
                self.stats.delta(snapshot.platform, time.perf_counter() - start)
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

        self._validate_and_store(snapshot, name, cur, bool(steps and steps[-1].op == "U"))
        return cur

    def _validate_and_store(self, snapshot: RegionSnapshot, name: str, cur: bytes, rebuilt: bool) -> None:
        entry = snapshot.assets[name].latest_entry
        expected_md5, expected_size = entry.md5, entry.size
        final_md5 = hashlib.md5(cur).hexdigest()
        if len(cur) != expected_size or final_md5 != expected_md5:
            raise IOError(
                f"Reconstructed {snapshot.region}/{snapshot.platform}/{name} mismatch: "
                f"size={len(cur)} (expected {expected_size}), md5={final_md5} (expected {expected_md5})"
            )

        # Unmodified and full replacement bundles were already stored by fetch_indexed_file.
        if rebuilt or not self._object_path(expected_md5).exists():
            self._store(expected_md5, cur)
