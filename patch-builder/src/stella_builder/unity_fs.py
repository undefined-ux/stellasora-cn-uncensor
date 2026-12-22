"""UnityFS inspection, raw-node texture byte patching, and Live2D /noncen/ -> /cen/ rewriting."""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import zlib

from PIL import Image
import UnityPy
from UnityPy.files.BundleFile import BundleFile
from UnityPy.streams import EndianBinaryReader

from .surgical_delta import surgical_repack_unityfs

SACTX_HASH_RE = re.compile(r"^(sactx-\d+-\d+x\d+-[^-]+-.+)-[0-9a-f]{8}$", re.IGNORECASE)


@dataclass(frozen=True)
class TextureInfo:
    name: str
    canonical_name: str
    path_id: int
    width: int
    height: int
    texture_format: int
    mip_count: int
    stream_node: str  # '.resS' node name in BundleFile.files (empty if inline)
    stream_offset: int
    stream_size: int
    raw_len: int
    raw_sha256: str
    is_stream: bool


@dataclass(frozen=True)
class AuthorizedSlice:
    texture_name: str
    foreign_texture_name: str
    node_name: str
    offset: int
    size: int
    cn_sha256: str
    foreign_sha256: str
    width: int
    height: int
    texture_format: int
    mip_count: int


@dataclass(frozen=True)
class BundleNode:
    name: str
    flags: int
    data: bytes


def canonical_texture_name(name: str) -> str:
    """Strip Unity SpriteAtlas trailing 8-hex pack hash from `sactx-*` names."""
    m = SACTX_HASH_RE.match(name)
    return m.group(1) if m else name


_readers: ContextVar[dict | None] = ContextVar("bundle_readers", default=None)


@contextmanager
def bundle_read_scope():
    """Reuse read-only Unity environments within one candidate, never across workers."""
    token = _readers.set({})
    try:
        yield
    finally:
        _readers.reset(token)


def _read_bundle(data: bytes):
    readers = _readers.get()
    if readers is None:
        return UnityPy.load(data)
    if data not in readers:
        readers[data] = UnityPy.load(data)
    return readers[data]


def _node_raw_bytes(file_obj) -> bytes:
    # UnityPy's bytes property copies the entire node, even when probed via hasattr.
    raw = getattr(file_obj, "bytes", None)
    if raw is None:
        raw = getattr(getattr(file_obj, "reader", None), "bytes", None)
    if raw is not None:
        return bytes(raw)
    raise TypeError(f"Unsupported UnityFS node type: {type(file_obj)!r}")


def extract_bundle_nodes(bundle_bytes: bytes) -> list[BundleNode]:
    """Return ordered decompressed UnityFS directory nodes (exact raw bytes + flags)."""
    env = _read_bundle(bundle_bytes)
    bf = env.file
    nodes: list[BundleNode] = []
    for name, f in bf.files.items():
        nodes.append(BundleNode(name=name, flags=int(getattr(f, "flags", 0)), data=_node_raw_bytes(f)))
    return nodes


class _CrcBundle(BundleFile):
    """Use UnityPy's decompressor, but skip object deserialization for a CRC-only read."""

    def read_files(self, reader, files):
        self.crc = 0
        for node in files:
            reader.Position = node.offset
            data = reader.read(node.size)
            if len(data) != node.size:
                raise ValueError(f"Truncated UnityFS node: {node.path}")
            self.crc = zlib.crc32(data, self.crc)


def compute_unity_bundle_crc32(bundle_bytes: bytes) -> int:
    """
    Compute Unity AssetBundle CRC32 (matches column 4 of `ss_{win,and,ios}.mani`):
    unsigned IEEE CRC32 across the concatenation of all decompressed UnityFS directory nodes.
    """
    readers = _readers.get()
    if readers is None or bundle_bytes not in readers:
        return _CrcBundle(EndianBinaryReader(bundle_bytes), None).crc & 0xFFFFFFFF
    crc = 0
    for node in extract_bundle_nodes(bundle_bytes):
        crc = zlib.crc32(node.data, crc)
    return crc & 0xFFFFFFFF


def _resolve_stream_node(stream_path: str, ress_nodes: dict[str, bytes]) -> str:
    if not stream_path:
        return ""
    base = stream_path.rsplit("/", 1)[-1]
    if base in ress_nodes:
        return base
    for k in ress_nodes:
        if k.endswith(base) or base.endswith(k):
            return k
    return ""


def inspect_textures(bundle_bytes: bytes) -> tuple[list[TextureInfo], dict[int, bytes]]:
    """
    Inspect all Texture2D objects in a bundle.
    Returns `(textures, raw_bytes_by_path_id)`.
    """
    env = _read_bundle(bundle_bytes)
    bf = env.file
    ress_nodes = {k: _node_raw_bytes(v) for k, v in bf.files.items() if k.endswith(".resS")}

    textures: list[TextureInfo] = []
    raw_by_pid: dict[int, bytes] = {}
    for obj in env.objects:
        if obj.type.name != "Texture2D":
            continue
        d = obj.read()
        sd = getattr(d, "m_StreamData", None)
        if sd is not None and int(sd.size) > 0:
            node_name = _resolve_stream_node(str(sd.path), ress_nodes)
            if not node_name:
                raise RuntimeError(f"Texture {d.m_Name!r} references missing stream node {sd.path!r}")
            off = int(sd.offset)
            sz = int(sd.size)
            raw = ress_nodes[node_name][off : off + sz]
            is_stream = True
        else:
            node_name = ""
            off = 0
            raw = bytes(getattr(d, "image_data", b"") or b"")
            sz = len(raw)
            is_stream = False

        sha = hashlib.sha256(raw).hexdigest()
        info = TextureInfo(
            name=str(d.m_Name),
            canonical_name=canonical_texture_name(str(d.m_Name)),
            path_id=int(obj.path_id),
            width=int(d.m_Width),
            height=int(d.m_Height),
            texture_format=int(d.m_TextureFormat),
            mip_count=int(getattr(d, "m_MipCount", 1)),
            stream_node=node_name,
            stream_offset=off,
            stream_size=sz,
            raw_len=len(raw),
            raw_sha256=sha,
            is_stream=is_stream,
        )
        textures.append(info)
        raw_by_pid[info.path_id] = raw
    return textures, raw_by_pid


def inspect_sprite_atlas_layouts(bundle_bytes: bytes) -> dict[str, dict[str, tuple[float, float, float, float]]]:
    """Return `{atlas_name: {sprite_key: (x, y, w, h)}}` to verify SpriteAtlas UV compatibility."""
    env = _read_bundle(bundle_bytes)
    out: dict[str, dict[str, tuple[float, float, float, float]]] = {}
    for obj in env.objects:
        if obj.type.name != "SpriteAtlas":
            continue
        sa = obj.read()
        rects: dict[str, tuple[float, float, float, float]] = {}
        for k, v in getattr(sa, "m_RenderDataMap", []):
            tr = v.textureRect
            rects[str(k)] = (round(float(tr.x), 3), round(float(tr.y), 3), round(float(tr.width), 3), round(float(tr.height), 3))
        out[str(sa.m_Name)] = rects
    return out


def inspect_container_paths(bundle_bytes: bytes) -> list[str]:
    """Return all asset paths from `AssetBundle.m_Container`."""
    env = _read_bundle(bundle_bytes)
    paths: list[str] = []
    for obj in env.objects:
        if obj.type.name == "AssetBundle":
            ab = obj.read()
            paths.extend(str(k) for k, _ in getattr(ab, "m_Container", []))
    return paths


def inspect_bundle_dependencies(bundle_bytes: bytes) -> list[str]:
    """Return all bundle dependency names from `AssetBundle.m_Dependencies`."""
    env = _read_bundle(bundle_bytes)
    deps: list[str] = []
    for obj in env.objects:
        if obj.type.name == "AssetBundle":
            ab = obj.read()
            deps.extend(str(d) for d in getattr(ab, "m_Dependencies", []) or [])
    return deps


def inspect_platform_manifest_rdeps(manifest_bundle_bytes: bytes) -> dict[str, list[str]]:
    """
    Parse the platform AssetBundleManifest bundle (e.g. `and.unity3d` / `win.unity3d`) and return
    a reverse-dependency map `{target_filename: [dependent_filenames]}` (all `.unity3d` suffixed).
    """
    env = UnityPy.load(manifest_bundle_bytes)
    rdeps: dict[str, set[str]] = {}
    for obj in env.objects:
        if obj.type.name != "AssetBundleManifest":
            continue
        tree = obj.read_typetree()
        names = {int(idx): str(name) for idx, name in tree.get("AssetBundleNames", [])}
        infos = {int(idx): info for idx, info in tree.get("AssetBundleInfos", [])}
        for idx, bname in names.items():
            info = infos.get(idx)
            if not info:
                continue
            dep_fn = bname if bname.endswith(".unity3d") else f"{bname}.unity3d"
            for dep_idx in info.get("AssetBundleDependencies", []):
                target_name = names.get(int(dep_idx))
                if not target_name:
                    continue
                target_fn = target_name if target_name.endswith(".unity3d") else f"{target_name}.unity3d"
                rdeps.setdefault(target_fn, set()).add(dep_fn)
    return {k: sorted(v) for k, v in rdeps.items()}


@dataclass(frozen=True)
class BundlePPtrSummary:
    """Compact cross-bundle PPtr summary for a single AssetBundle's SerializedFile."""

    bundle_name: str
    cab_name: str
    own_path_ids: frozenset[int]
    external_refs: dict[str, frozenset[int]]  # external CAB-* name -> referenced m_PathIDs


def _collect_external_pptrs(node, externals: list, out: dict[str, set[int]]) -> None:
    if isinstance(node, dict):
        if "m_FileID" in node and "m_PathID" in node:
            fid = int(node["m_FileID"])
            if 0 < fid <= len(externals):
                ext_path = str(getattr(externals[fid - 1], "path", ""))
                if ext_path.startswith("archive:/"):
                    parts = ext_path.split("/")
                    if len(parts) >= 2 and parts[1]:
                        out.setdefault(parts[1], set()).add(int(node["m_PathID"]))
            return
        for v in node.values():
            if isinstance(v, (dict, list)):
                _collect_external_pptrs(v, externals, out)
    elif isinstance(node, list):
        for item in node:
            if isinstance(item, (dict, list)):
                _collect_external_pptrs(item, externals, out)


def inspect_bundle_pptrs(bundle_name: str, bundle_bytes: bytes) -> BundlePPtrSummary | None:
    """
    Inspect a UnityFS bundle's primary SerializedFile (`CAB-*`) and return its own object
    `m_PathID` set together with every external `archive:/CAB-...` `m_PathID` it references.
    """
    env = _read_bundle(bundle_bytes)
    for cab_name, sf in env.file.files.items():
        if not hasattr(sf, "objects"):
            continue
        own_pids = frozenset(int(pid) for pid in sf.objects.keys())
        externals = list(getattr(sf, "externals", []) or [])
        ext_refs: dict[str, set[int]] = {}
        if externals:
            # Embedded schemas are shared by many objects. Unknown or dynamic types
            # must still go through the full scan.
            may_reference = {}
            for obj in sf.objects.values():
                schema = getattr(getattr(obj, "serialized_type", None), "node", None)
                if schema is not None and hasattr(schema, "traverse"):
                    key = id(schema)
                    if key not in may_reference:
                        may_reference[key] = any(
                            field.m_Name == "m_FileID" or field.m_Type in ("ReferencedObject", "ManagedReferencesRegistry")
                            for field in schema.traverse()
                        )
                    if not may_reference[key]:
                        continue
                try:
                    tree = obj.read_typetree()
                except Exception:
                    continue
                _collect_external_pptrs(tree, externals, ext_refs)
        return BundlePPtrSummary(
            bundle_name=bundle_name,
            cab_name=str(cab_name),
            own_path_ids=own_pids,
            external_refs={k: frozenset(v) for k, v in ext_refs.items()},
        )
    return None


def inspect_object_multiset(bundle_bytes: bytes) -> Counter[tuple[str, str]]:
    """
    Compute multiset of `(class_name, sha256(raw_serialized_data))` for all non-AssetBundle
    objects — matching `xtlr-uncensor`'s Live2D object integrity verification.
    """
    env = _read_bundle(bundle_bytes)
    counts: Counter[tuple[str, str]] = Counter()
    for obj in env.objects:
        if obj.type.name == "AssetBundle":
            continue
        raw = obj.get_raw_data()
        counts[(obj.type.name, hashlib.sha256(raw).hexdigest())] += 1
    return counts


def patch_bundle_textures(
    cn_bytes: bytes,
    replacements: list[tuple[AuthorizedSlice, bytes]],
) -> bytes:
    """
    Reconstruct a UnityFS bundle using `cn_bytes` as the immutable base, overwriting ONLY the
    exact authorized `.resS` byte slices. Every other decompressed node (including `CAB-*`
    SerializedFile headers, object tree, path_ids, container paths, and non-target textures)
    is preserved verbatim byte-for-byte.
    """
    if not replacements:
        return cn_bytes

    env = _read_bundle(cn_bytes)
    bf = env.file

    # Snapshot every decompressed node as mutable bytearray only where patched.
    node_buffers: dict[str, bytearray] = {}
    node_flags: dict[str, int] = {}
    for name, f in bf.files.items():
        node_buffers[name] = bytearray(_node_raw_bytes(f))
        node_flags[name] = int(getattr(f, "flags", 0))

    # Validate non-overlapping slices and apply in-place.
    seen_ranges: dict[str, list[tuple[int, int]]] = {}
    for sl, foreign_raw in replacements:
        if sl.node_name not in node_buffers:
            raise ValueError(f"Target stream node {sl.node_name!r} not found in CN bundle")
        if len(foreign_raw) != sl.size:
            raise ValueError(
                f"Replacement byte length mismatch for {sl.texture_name}: "
                f"got {len(foreign_raw)}, expected {sl.size}"
            )
        buf = node_buffers[sl.node_name]
        end = sl.offset + sl.size
        if sl.offset < 0 or end > len(buf):
            raise ValueError(f"Slice out of bounds for {sl.texture_name}: [{sl.offset}:{end}] > {len(buf)}")
        for prev_s, prev_e in seen_ranges.setdefault(sl.node_name, []):
            if not (end <= prev_s or sl.offset >= prev_e):
                raise ValueError(f"Overlapping slice detected on {sl.node_name} for {sl.texture_name}")
        seen_ranges[sl.node_name].append((sl.offset, end))

        actual_cn_sha = hashlib.sha256(buf[sl.offset:end]).hexdigest()
        if actual_cn_sha != sl.cn_sha256:
            raise ValueError(f"CN slice SHA256 mismatch before patch on {sl.texture_name}")
        actual_foreign_sha = hashlib.sha256(foreign_raw).hexdigest()
        if actual_foreign_sha != sl.foreign_sha256:
            raise ValueError(f"Foreign slice SHA256 mismatch before patch on {sl.texture_name}")

        buf[sl.offset:end] = foreign_raw

    # Use surgical block-preserving UnityFS repack so untouched compressed LZ4HC blocks are copied verbatim!
    new_nodes = [(name, node_flags[name], bytes(node_buffers[name])) for name in bf.files.keys()]
    return surgical_repack_unityfs(cn_bytes, new_nodes)


def rewrite_l2d_noncen_to_cen(foreign_bytes: bytes) -> bytes:
    """
    Rewrite a Foreign Live2D bundle's `AssetBundle.m_Container` entries from `/noncen/` to
    `/cen/`, leaving all non-AssetBundle objects and `.resS` nodes untouched, and preserving
    untouched compressed UnityFS blocks verbatim via surgical repacking.
    """
    env = UnityPy.load(foreign_bytes)
    bf = env.file

    rewritten_entries = 0
    for obj in env.objects:
        if obj.type.name == "AssetBundle":
            ab = obj.read()
            new_container = []
            for k, v in ab.m_Container:
                if "/noncen/" in k:
                    rewritten_entries += 1
                    new_container.append((k.replace("/noncen/", "/cen/"), v))
                else:
                    new_container.append((k, v))
            ab.m_Container = new_container
            ab.save()

    if rewritten_entries == 0:
        raise ValueError("No '/noncen/' container entries found to rewrite in Live2D bundle")

    new_nodes: list[tuple[str, int, bytes]] = []
    for name, f in bf.files.items():
        n_flags = int(getattr(f, "flags", 0))
        if name.endswith(".resS"):
            new_nodes.append((name, n_flags, _node_raw_bytes(f)))
        else:
            new_nodes.append((name, n_flags, bytes(f.save())))

    return surgical_repack_unityfs(foreign_bytes, new_nodes)


class TexturePairDecoder:
    """Index the two bundles once and own decoded image buffers for one pair at a time."""

    def __init__(self, cn_bytes: bytes, foreign_bytes: bytes):
        self._cn = self._index(cn_bytes)
        self._foreign = self._index(foreign_bytes)

    @staticmethod
    def _index(data: bytes):
        env = _read_bundle(data)
        return {int(obj.path_id): obj for obj in env.objects if obj.type.name == "Texture2D"}

    @contextmanager
    def open(self, cn_pid: int, foreign_pid: int) -> Iterator[tuple[Image.Image, Image.Image] | None]:
        with ExitStack() as stack:
            try:
                cn = self._cn[cn_pid].read().image
                stack.callback(cn.close)
                foreign = self._foreign[foreign_pid].read().image
                stack.callback(foreign.close)
            except Exception:
                # Unsupported codecs or missing PIDs must never turn into a noise classification.
                yield None
                return
            yield cn, foreign


def export_texture_png(bundle_bytes: bytes, texture_name: str, out_path: Path) -> bool:
    """Decode and save a named Texture2D as PNG (for manual visual audit of covers/icons)."""
    env = UnityPy.load(bundle_bytes)
    for obj in env.objects:
        if obj.type.name == "Texture2D":
            d = obj.read()
            if str(d.m_Name) == texture_name:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                d.image.save(out_path)
                return True
    return False
