"""Art bundle detection, texture diffing, and replacement strategy classification."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any

from .unity_fs import (
    AuthorizedSlice,
    TextureInfo,
    inspect_container_paths,
    inspect_sprite_atlas_layouts,
    inspect_textures,
)

BUNDLE_FAMILY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("char_avg_2d", re.compile(r"^char_avg_2d_avg\d+_\d+\.unity3d$")),
    ("char_2d", re.compile(r"^char_2d_\d+\.unity3d$")),
    ("char_l2d", re.compile(r"^char_l2d_\d+\.unity3d$")),
    ("disc_l2d", re.compile(r"^disc_l2d_\d+\.unity3d$")),
    ("disc", re.compile(r"^disc_\d+\.unity3d$")),
    ("icon", re.compile(r"^icon-[0-9a-f]+\.unity3d$")),
    ("npc_2d", re.compile(r"^npc_2d_\d+\.unity3d$")),
    ("npc_l2d", re.compile(r"^npc_l2d_\d+\.unity3d$")),
    ("ui_gachacover_cover", re.compile(r"^ui_gachacover_cover_\d+\.unity3d$")),
]

DEFAULT_ICON_ALLOW_PREFIXES = ("head_", "outfit_", "ep_character_", "ep_event", "fatecard_")
DEFAULT_ICON_DENY_SUBSTRINGS = ("_lang", "dictionary_", "tab_")

# Default texture-level exclusions matching xtlr-uncensor disclosures (e.g. JP placeholder text).
DEFAULT_EXCLUDE_TEXTURES: dict[str, list[str]] = {
    "ui_gachacover_cover_20161.unity3d": ["bg_gacha_20161"],
}


@dataclass
class BuildPolicy:
    icon_allow_prefixes: tuple[str, ...] = DEFAULT_ICON_ALLOW_PREFIXES
    icon_deny_substrings: tuple[str, ...] = DEFAULT_ICON_DENY_SUBSTRINGS
    exclude_textures: dict[str, list[str]] = field(default_factory=lambda: {k: list(v) for k, v in DEFAULT_EXCLUDE_TEXTURES.items()})
    skip_bundles: set[str] = field(default_factory=set)
    enabled_families: set[str] | None = None  # None = all 9 art families

    @classmethod
    def from_json(cls, path: Path) -> "BuildPolicy":
        raw = json.loads(path.read_text(encoding="utf-8"))
        return cls(
            icon_allow_prefixes=tuple(raw.get("icon_allow_prefixes", DEFAULT_ICON_ALLOW_PREFIXES)),
            icon_deny_substrings=tuple(raw.get("icon_deny_substrings", DEFAULT_ICON_DENY_SUBSTRINGS)),
            exclude_textures=raw.get("exclude_textures", DEFAULT_EXCLUDE_TEXTURES),
            skip_bundles=set(raw.get("skip_bundles", [])),
            enabled_families=set(raw["enabled_families"]) if raw.get("enabled_families") else None,
        )

    def is_icon_texture_allowed(self, tex_name: str) -> bool:
        low = tex_name.lower()
        if any(bad in low for bad in self.icon_deny_substrings):
            return False
        return low.startswith(self.icon_allow_prefixes)

    def is_texture_excluded(self, bundle_name: str, tex_name: str) -> bool:
        return tex_name in self.exclude_textures.get(bundle_name, ())


@dataclass(frozen=True)
class ExceptionNote:
    kind: str  # 'spec_mismatch' | 'excluded_texture' | 'missing_l2d_path' | 'deferred_cover' | 'official_covered'
    subject: str
    detail: str


@dataclass
class BundlePlan:
    name: str
    family: str
    layer: str  # 'IR' or 'PS'
    strategy: str  # 'patch_textures' | 'rewrite_l2d_cen' | 'reuse_foreign' | 'skip'
    reason: str
    authorized_slices: list[AuthorizedSlice] = field(default_factory=list)
    exceptions: list[ExceptionNote] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)


def classify_bundle_family(filename: str) -> str | None:
    """Return the art bundle family name if `filename` is a managed art bundle, else None."""
    for family, pat in BUNDLE_FAMILY_PATTERNS:
        if pat.match(filename):
            return family
    return None


def _spec_compatible(c: TextureInfo, f: TextureInfo) -> bool:
    return (
        c.is_stream
        and f.is_stream
        and c.width == f.width
        and c.height == f.height
        and c.texture_format == f.texture_format
        and c.mip_count == f.mip_count
        and c.raw_len == f.raw_len
        and c.stream_size == f.stream_size
    )


def _pair_textures(
    cn_textures: list[TextureInfo],
    foreign_textures: list[TextureInfo],
) -> tuple[list[tuple[TextureInfo, TextureInfo, bool]], list[TextureInfo], list[TextureInfo]]:
    """
    Match CN and Foreign Texture2D objects.
    Returns `(pairs, cn_only, foreign_only)` where each pair is `(cn_tex, foreign_tex, matched_by_sactx_canonical)`.
    """
    f_by_name: dict[str, list[TextureInfo]] = {}
    for t in foreign_textures:
        f_by_name.setdefault(t.name, []).append(t)

    matched_foreign_pids: set[int] = set()
    pairs: list[tuple[TextureInfo, TextureInfo, bool]] = []
    unmatched_cn: list[TextureInfo] = []

    # Pass 1: exact name match (1:1 unique names)
    for ct in cn_textures:
        cands = [ft for ft in f_by_name.get(ct.name, []) if ft.path_id not in matched_foreign_pids]
        if len(cands) == 1:
            pairs.append((ct, cands[0], False))
            matched_foreign_pids.add(cands[0].path_id)
        else:
            unmatched_cn.append(ct)

    # Pass 2: sactx-* canonical match (stripping trailing 8-hex pack hash)
    f_by_canon: dict[str, list[TextureInfo]] = {}
    for t in foreign_textures:
        if t.path_id not in matched_foreign_pids:
            f_by_canon.setdefault(t.canonical_name, []).append(t)

    cn_only: list[TextureInfo] = []
    for ct in unmatched_cn:
        cands = [ft for ft in f_by_canon.get(ct.canonical_name, []) if ft.path_id not in matched_foreign_pids]
        if len(cands) == 1:
            pairs.append((ct, cands[0], True))
            matched_foreign_pids.add(cands[0].path_id)
        else:
            cn_only.append(ct)

    foreign_only = [ft for ft in foreign_textures if ft.path_id not in matched_foreign_pids]
    return pairs, cn_only, foreign_only


def analyze_bundle_pair(
    name: str,
    family: str,
    layer: str,
    cn_bytes: bytes,
    foreign_bytes: bytes,
    policy: BuildPolicy,
    prefer_alias_when_safe: bool = False,
    foreign_direct_static: bool = False,
    foreign_base_dependencies: list[str] | set[str] | None = None,
) -> tuple[BundlePlan, dict[int, bytes]]:
    """
    Inspect a CN vs Foreign bundle pair and determine the exact build strategy, authorized
    slices, and disclosed exceptions.

    Returns `(plan, foreign_raw_by_path_id)` so callers can immediately execute patching without
    parsing the Foreign bundle a second time.
    """
    if name in policy.skip_bundles:
        return BundlePlan(name=name, family=family, layer=layer, strategy="skip", reason="explicitly_skipped_by_policy"), {}

    # 1. Live2D families (`char_l2d`, `npc_l2d`, `disc_l2d`): `/cen/` vs `/noncen/` detection
    if family in ("char_l2d", "npc_l2d", "disc_l2d"):
        cn_paths = inspect_container_paths(cn_bytes)
        foreign_paths = inspect_container_paths(foreign_bytes)
        cn_has_cen = any("/cen/" in p for p in cn_paths)
        foreign_has_noncen = any("/noncen/" in p for p in foreign_paths)

        if cn_has_cen and foreign_has_noncen:
            rewritten_set = {p.replace("/noncen/", "/cen/") for p in foreign_paths}
            missing = sorted(set(cn_paths) - rewritten_set)
            exceptions = [
                ExceptionNote(
                    kind="missing_l2d_path",
                    subject=mp,
                    detail="CN container path absent in Foreign bundle after /noncen/ -> /cen/ rewrite (disclosed)",
                )
                for mp in missing
            ]
            return (
                BundlePlan(
                    name=name,
                    family=family,
                    layer=layer,
                    strategy="rewrite_l2d_cen",
                    reason="cn_uses_cen_container_paths",
                    exceptions=exceptions,
                    stats={
                        "cn_container_count": len(cn_paths),
                        "foreign_container_count": len(foreign_paths),
                        "missing_cn_paths": len(missing),
                    },
                ),
                {},
            )

        # Non-cen L2D bundle: check if textures actually differ before replacing
        cn_tex, _ = inspect_textures(cn_bytes)
        f_tex, f_raw = inspect_textures(foreign_bytes)
        pairs, cn_only, f_only = _pair_textures(cn_tex, f_tex)
        diff_pairs = [(c, f) for c, f, _ in pairs if c.raw_sha256 != f.raw_sha256]
        if not diff_pairs and not f_only:
            return (
                BundlePlan(
                    name=name,
                    family=family,
                    layer=layer,
                    strategy="skip",
                    reason="noncen_l2d_no_texture_diff",
                    stats={"cn_textures": len(cn_tex), "foreign_textures": len(f_tex)},
                ),
                {},
            )
        return (
            BundlePlan(
                name=name,
                family=family,
                layer=layer,
                strategy="reuse_foreign",
                reason="noncen_l2d_texture_diff",
                stats={"diff_textures": len(diff_pairs), "cn_only": len(cn_only), "foreign_only": len(f_only)},
            ),
            f_raw,
        )

    # 2. All non-L2D bundles: inspect Texture2D & SpriteAtlas layouts
    cn_tex, _ = inspect_textures(cn_bytes)
    f_tex, f_raw = inspect_textures(foreign_bytes)
    pairs, cn_only, f_only = _pair_textures(cn_tex, f_tex)

    same_count = sum(1 for c, f, _ in pairs if c.raw_sha256 == f.raw_sha256)
    diff_triples = [(c, f, via_sactx) for c, f, via_sactx in pairs if c.raw_sha256 != f.raw_sha256]

    # 2a. Icon packs (`icon-*`): MUST use CN base + strict whitelist + strict spec match
    if family == "icon":
        authorized: list[AuthorizedSlice] = []
        exceptions: list[ExceptionNote] = []
        disallowed_diff = 0
        allowed_same = sum(1 for c, f, _ in pairs if c.raw_sha256 == f.raw_sha256 and policy.is_icon_texture_allowed(c.name))

        for c, f, _ in diff_triples:
            if not policy.is_icon_texture_allowed(c.name):
                disallowed_diff += 1
                continue
            if policy.is_texture_excluded(name, c.name):
                exceptions.append(ExceptionNote("excluded_texture", c.name, "Excluded by build policy"))
                continue
            if not _spec_compatible(c, f):
                exceptions.append(
                    ExceptionNote(
                        kind="spec_mismatch",
                        subject=c.name,
                        detail=(
                            f"CN=({c.width}x{c.height}, fmt={c.texture_format}, mips={c.mip_count}, len={c.raw_len}) "
                            f"vs Foreign=({f.width}x{f.height}, fmt={f.texture_format}, mips={f.mip_count}, len={f.raw_len})"
                        ),
                    )
                )
                continue
            authorized.append(
                AuthorizedSlice(
                    texture_name=c.name,
                    foreign_texture_name=f.name,
                    node_name=c.stream_node,
                    offset=c.stream_offset,
                    size=c.stream_size,
                    cn_sha256=c.raw_sha256,
                    foreign_sha256=f.raw_sha256,
                    width=c.width,
                    height=c.height,
                    texture_format=c.texture_format,
                    mip_count=c.mip_count,
                )
            )

        strategy = "patch_textures" if authorized else "skip"
        reason = f"icon_whitelist_patch_{len(authorized)}_textures" if authorized else "icon_no_compatible_allowed_diffs"
        return (
            BundlePlan(
                name=name,
                family=family,
                layer=layer,
                strategy=strategy,
                reason=reason,
                authorized_slices=authorized,
                exceptions=exceptions,
                stats={
                    "cn_textures": len(cn_tex),
                    "foreign_textures": len(f_tex),
                    "same_textures": same_count,
                    "allowed_same_textures": allowed_same,
                    "patched_textures": len(authorized),
                    "spec_mismatch_count": sum(1 for e in exceptions if e.kind == "spec_mismatch"),
                    "disallowed_diff_count": disallowed_diff,
                    "cn_only_textures": len(cn_only),
                },
            ),
            f_raw,
        )

    # 2b. Gacha covers (`ui_gachacover_cover_*`): CN base texture patching + exclusion & spec guard
    if family == "ui_gachacover_cover":
        authorized = []
        exceptions = []
        for c, f, _ in diff_triples:
            if policy.is_texture_excluded(name, c.name):
                exceptions.append(
                    ExceptionNote(
                        kind="excluded_texture",
                        subject=c.name,
                        detail="Excluded by policy (e.g. localized/placeholder background kept as CN)",
                    )
                )
                continue
            if not _spec_compatible(c, f):
                exceptions.append(
                    ExceptionNote(
                        kind="deferred_cover",
                        subject=c.name,
                        detail=(
                            f"Incompatible cover texture spec: "
                            f"CN=({c.width}x{c.height}, fmt={c.texture_format}, len={c.raw_len}) "
                            f"vs Foreign=({f.width}x{f.height}, fmt={f.texture_format}, len={f.raw_len})"
                        ),
                    )
                )
                continue
            authorized.append(
                AuthorizedSlice(
                    texture_name=c.name,
                    foreign_texture_name=f.name,
                    node_name=c.stream_node,
                    offset=c.stream_offset,
                    size=c.stream_size,
                    cn_sha256=c.raw_sha256,
                    foreign_sha256=f.raw_sha256,
                    width=c.width,
                    height=c.height,
                    texture_format=c.texture_format,
                    mip_count=c.mip_count,
                )
            )

        # Defer the whole cover if no compatible diffs exist, or if any non-excluded texture has a spec mismatch
        has_mismatch = any(e.kind == "deferred_cover" for e in exceptions)
        if not authorized or has_mismatch:
            return (
                BundlePlan(
                    name=name,
                    family=family,
                    layer=layer,
                    strategy="skip",
                    reason="cover_deferred_spec_mismatch" if has_mismatch else "cover_no_compatible_diffs",
                    exceptions=exceptions,
                    stats={"cn_textures": len(cn_tex), "foreign_textures": len(f_tex), "diff_count": len(diff_triples)},
                ),
                {},
            )
        # In compact proxy-delta mode, clean covers (no excluded textures, no spec mismatch,
        # and direct static Foreign CDN file) can be aliased directly with 0 local bytes!
        has_excluded = any(e.kind == "excluded_texture" for e in exceptions)
        if prefer_alias_when_safe and foreign_direct_static and not has_excluded and not cn_only:
            return (
                BundlePlan(
                    name=name,
                    family=family,
                    layer=layer,
                    strategy="reuse_foreign",
                    reason=f"cover_clean_direct_alias_{len(authorized)}_diffs",
                    exceptions=exceptions,
                    stats={"cn_textures": len(cn_tex), "foreign_textures": len(f_tex), "diff_count": len(authorized)},
                ),
                {},
            )

        return (
            BundlePlan(
                name=name,
                family=family,
                layer=layer,
                strategy="patch_textures",
                reason=f"cover_patch_{len(authorized)}_textures",
                authorized_slices=authorized,
                exceptions=exceptions,
                stats={"cn_textures": len(cn_tex), "foreign_textures": len(f_tex), "patched_textures": len(authorized)},
            ),
            f_raw,
        )

    # 2c. Story (`char_avg_2d_*`) & Static 2D (`char_2d_*`, `npc_2d_*`, `disc_*`):
    # Critical cross-bundle PPtr invariant:
    # If this bundle depends on ANY bundle replaced with a Foreign-based bundle (e.g. a
    # `char_l2d_*` / `disc_l2d_*` built via `rewrite_l2d_cen`), keeping a CN-based SerializedFile
    # (`skip` or `patch_textures`) breaks 100% of cross-bundle `PPtr(m_FileID, m_PathID)` refs
    # into the Foreign Live2D CAB (e.g. blank characters / Cubism NullReferenceExceptions).
    if foreign_base_dependencies:
        dep_list = sorted(foreign_base_dependencies)
        cn_paths = set(inspect_container_paths(cn_bytes))
        foreign_paths = set(inspect_container_paths(foreign_bytes))
        missing_paths = sorted(cn_paths - foreign_paths)
        exceptions = [
            ExceptionNote(
                kind="missing_container_path",
                subject=mp,
                detail="CN container path absent in Foreign bundle promoted for cross-bundle PPtr consistency",
            )
            for mp in missing_paths
        ]
        return (
            BundlePlan(
                name=name,
                family=family,
                layer=layer,
                strategy="reuse_foreign",
                reason=f"dependent_on_foreign_bundle:{','.join(dep_list)}",
                exceptions=exceptions,
                stats={
                    "cn_textures": len(cn_tex),
                    "foreign_textures": len(f_tex),
                    "same": same_count,
                    "diff_pairs": len(diff_triples),
                    "cn_only": len(cn_only),
                    "foreign_only": len(f_only),
                    "foreign_dependencies": dep_list,
                    "missing_cn_paths": len(missing_paths),
                },
            ),
            f_raw,
        )

    # Guard against `char_avg_2d_avg1_111/112/149`: all common textures are ALREADY identical AND CN has extra textures!
    if not diff_triples and not f_only:
        exceptions = []
        if cn_only:
            exceptions.append(
                ExceptionNote(
                    kind="official_covered",
                    subject=name,
                    detail=f"All {same_count} common textures already match Foreign; CN has {len(cn_only)} extra textures to preserve",
                )
            )
        return (
            BundlePlan(
                name=name,
                family=family,
                layer=layer,
                strategy="skip",
                reason="official_covered_no_write" if cn_only else "textures_identical",
                exceptions=exceptions,
                stats={"cn_textures": len(cn_tex), "foreign_textures": len(f_tex), "same": same_count, "cn_only": len(cn_only)},
            ),
            {},
        )

    # Check if we can cleanly patch on CN base (preferred for PS-layer bundles like avg3_173/174,
    # or whenever all diffs are spec-compatible and SpriteAtlas rects match).
    can_inplace_patch = bool(diff_triples) and not f_only and all(_spec_compatible(c, f) for c, f, _ in diff_triples)
    if can_inplace_patch and any(via_sactx for _, _, via_sactx in diff_triples):
        cn_atlases = inspect_sprite_atlas_layouts(cn_bytes)
        f_atlases = inspect_sprite_atlas_layouts(foreign_bytes)
        if cn_atlases != f_atlases:
            can_inplace_patch = False

    # In compact proxy-delta mode, standalone 2D bundles (disc, char_2d, npc_2d, char_avg_2d) with
    # a direct static Foreign CDN file can be aliased directly even if CN updated them in PS!
    if prefer_alias_when_safe and foreign_direct_static:
        return (
            BundlePlan(
                name=name,
                family=family,
                layer=layer,
                strategy="reuse_foreign",
                reason="standalone_direct_alias_foreign",
                stats={
                    "cn_textures": len(cn_tex),
                    "foreign_textures": len(f_tex),
                    "same": same_count,
                    "diff_pairs": len(diff_triples),
                    "cn_only": len(cn_only),
                    "foreign_only": len(f_only),
                },
            ),
            f_raw,
        )

    if can_inplace_patch and layer == "PS":
        authorized = [
            AuthorizedSlice(
                texture_name=c.name,
                foreign_texture_name=f.name,
                node_name=c.stream_node,
                offset=c.stream_offset,
                size=c.stream_size,
                cn_sha256=c.raw_sha256,
                foreign_sha256=f.raw_sha256,
                width=c.width,
                height=c.height,
                texture_format=c.texture_format,
                mip_count=c.mip_count,
            )
            for c, f, _ in diff_triples
        ]
        return (
            BundlePlan(
                name=name,
                family=family,
                layer=layer,
                strategy="patch_textures",
                reason=f"cn_base_patch_{len(authorized)}_textures",
                authorized_slices=authorized,
                stats={
                    "cn_textures": len(cn_tex),
                    "foreign_textures": len(f_tex),
                    "patched_textures": len(authorized),
                    "cn_only_preserved": len(cn_only),
                },
            ),
            f_raw,
        )

    # Otherwise standalone IR bundle with real texture/atlas differences -> direct Foreign reuse
    return (
        BundlePlan(
            name=name,
            family=family,
            layer=layer,
            strategy="reuse_foreign",
            reason="standalone_art_diff_reuse_foreign",
            stats={
                "cn_textures": len(cn_tex),
                "foreign_textures": len(f_tex),
                "same": same_count,
                "diff_pairs": len(diff_triples),
                "cn_only": len(cn_only),
                "foreign_only": len(f_only),
            },
        ),
        f_raw,
    )
