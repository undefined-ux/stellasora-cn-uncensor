"""Official manifest (.mani) parsing and CDN patch-chain resolution."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import re

PATCH_ENTRY_RE = re.compile(r"^p_(\d+)_([und])\.(.+)$")


@dataclass(frozen=True)
class ManifestEntry:
    name: str
    md5: str
    size: int
    crc: str = ""
    extra: str = ""


@dataclass
class ParsedManifest:
    headers: dict[str, str]
    patch_files: list[PatchFileRecord]
    entries: dict[str, ManifestEntry]
    raw_bytes: bytes

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.raw_bytes).hexdigest()

    @property
    def res_ver(self) -> str:
        return self.headers.get("RES_VER", "")

    @property
    def client_ver(self) -> str:
        return self.headers.get("CLIENT_VER", "")

    @property
    def game_ver(self) -> str:
        return self.headers.get("GAME_VER", "")

    @property
    def bin_diff_patch_ver(self) -> int:
        val = self.headers.get("BIN_DIFF_PATCH_VER", "0").strip()
        return int(val) if val.isdigit() else 0


@dataclass(frozen=True)
class PatchFileRecord:
    patch_version: int
    op: str  # 'U' (bsdiff4 update), 'N' (new full file), 'D' (deleted)
    patch_filename: str
    target_name: str
    patch_md5: str
    patch_size: int
    target_md5: str


@dataclass
class ResolvedAssetState:
    """Resolved latest state of an asset across base manifest + incremental patches."""

    name: str
    layer: str  # 'IR' (unchanged from base) or 'PS' (patched or added after base)
    base_entry: ManifestEntry | None
    latest_entry: ManifestEntry
    patch_steps: list[PatchFileRecord] = field(default_factory=list)


def parse_manifest(raw: bytes) -> ParsedManifest:
    """Parse an official `ss_*.mani`, `p_*_m.ss_*.mani`, or `install_resource_manifest.mani` file."""
    text = raw.decode("utf-8-sig", errors="replace")
    headers: dict[str, str] = {}
    patch_files: list[PatchFileRecord] = []
    entries: dict[str, ManifestEntry] = {}

    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("$BIN_DIFF_PATCH_FILE:"):
            spec = s.split(":", 1)[1]
            parts = spec.split("|")
            if len(parts) >= 5:
                pname = parts[0]
                m = PATCH_ENTRY_RE.match(pname)
                if m:
                    pver = int(m.group(1))
                    target = m.group(3)
                    op = parts[4].strip().upper()
                    patch_files.append(
                        PatchFileRecord(
                            patch_version=pver,
                            op=op,
                            patch_filename=pname,
                            target_name=target,
                            patch_md5=parts[1].strip().lower(),
                            patch_size=int(parts[2]) if parts[2].isdigit() else 0,
                            target_md5=parts[3].lstrip("@").strip().lower(),
                        )
                    )
            continue
        if s.startswith("$"):
            k, sep, v = s[1:].partition(":")
            if sep and k not in headers:
                headers[k] = v.strip()
            continue

        parts = s.split("|")
        if len(parts) >= 3 and parts[2].isdigit():
            name = parts[0]
            entries[name] = ManifestEntry(
                name=name,
                md5=parts[1].lower(),
                size=int(parts[2]),
                crc=parts[3] if len(parts) > 3 else "",
                extra="|".join(parts[4:]) if len(parts) > 4 else "",
            )

    return ParsedManifest(headers=headers, patch_files=patch_files, entries=entries, raw_bytes=raw)


def resolve_manifest_chain(
    base_main: ParsedManifest,
    patch_manifests: list[tuple[int, ParsedManifest]],
    base_add: ParsedManifest | None = None,
) -> tuple[ParsedManifest, dict[str, ResolvedAssetState]]:
    """
    Resolve the exact latest manifest and per-asset reconstruction steps from base + ordered
    `p_1_m` .. `p_K_m` patch manifests.

    Note:
    - Assets never modified by patches 1..K (whose base entry equals latest entry) correspond
      to the base layer (`IR` on PC, unless overridden by a patch).
    - Assets added (`N`) or patched (`U`) by patches 1..K correspond to the patch layer (`PS`).
    """
    base_entries: dict[str, ManifestEntry] = dict(base_main.entries)
    if base_add is not None:
        for k, v in base_add.entries.items():
            base_entries.setdefault(k, v)

    latest_manifest = base_main
    latest_entries: dict[str, ManifestEntry] = dict(base_entries)
    steps_by_target: dict[str, list[PatchFileRecord]] = {}

    for pver, pm in sorted(patch_manifests, key=lambda x: x[0]):
        latest_manifest = pm
        # Patch manifests are full snapshots of the main manifest at version `pver`.
        # Keep any `_add.mani` entries that are not superseded.
        merged = dict(base_add.entries) if base_add is not None else {}
        merged.update(pm.entries)
        latest_entries = merged
        for rec in pm.patch_files:
            if rec.patch_version != pver:
                continue
            target_md5 = pm.entries[rec.target_name].md5 if rec.target_name in pm.entries else rec.target_md5
            updated_rec = PatchFileRecord(
                patch_version=rec.patch_version,
                op=rec.op,
                patch_filename=rec.patch_filename,
                target_name=rec.target_name,
                patch_md5=rec.patch_md5,
                patch_size=rec.patch_size,
                target_md5=target_md5,
            )
            steps_by_target.setdefault(rec.target_name, []).append(updated_rec)

    resolved: dict[str, ResolvedAssetState] = {}
    for name, latest_entry in latest_entries.items():
        base_entry = base_entries.get(name)
        steps = steps_by_target.get(name, [])
        # Trim steps before the last full 'N' replacement so we don't apply obsolete diffs.
        last_n = -1
        for i, st in enumerate(steps):
            if st.op == "N":
                last_n = i
        if last_n >= 0:
            steps = steps[last_n:]
        is_patched = bool(steps) or (base_entry is None) or (base_entry.md5 != latest_entry.md5)
        layer = "PS" if is_patched else "IR"
        resolved[name] = ResolvedAssetState(
            name=name,
            layer=layer,
            base_entry=base_entry,
            latest_entry=latest_entry,
            patch_steps=steps,
        )

    return latest_manifest, resolved
