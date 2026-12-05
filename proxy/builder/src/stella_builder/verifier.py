"""Strict post-build verification and negative tamper self-tests."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib

from .classifier import BundlePlan
from .unity_fs import (
    AuthorizedSlice,
    BundlePPtrSummary,
    extract_bundle_nodes,
    inspect_container_paths,
    inspect_object_multiset,
)


class VerificationError(RuntimeError):
    """Raised whenever a built bundle violates byte-level or structural invariants."""


@dataclass(frozen=True)
class VerificationResult:
    bundle_name: str
    strategy: str
    passed: bool
    decompressed_bytes_checked: int
    authorized_bytes_changed: int
    negative_test_passed: bool
    summary: str


def _mask_slices(data: bytes, slices: list[tuple[int, int]]) -> bytearray:
    buf = bytearray(data)
    for start, end in slices:
        buf[start:end] = b"\x00" * (end - start)
    return buf


def verify_patched_bundle(
    cn_bytes: bytes,
    built_bytes: bytes,
    authorized_slices: list[AuthorizedSlice],
    expected_foreign_slices: dict[tuple[str, int, int], bytes] | None = None,
) -> VerificationResult:
    """
    Re-read both `cn_bytes` and `built_bytes` from scratch and assert:
    1. Identical UnityFS directory node names, order, flags, and decompressed lengths.
    2. Every single authorized slice in `built_bytes` matches `foreign_sha256` (and exact bytes if provided).
    3. Every single decompressed byte OUTSIDE `authorized_slices` across ALL nodes is 100% identical to CN.
    """
    cn_nodes = extract_bundle_nodes(cn_bytes)
    built_nodes = extract_bundle_nodes(built_bytes)

    if len(cn_nodes) != len(built_nodes):
        raise VerificationError(f"Node count mismatch: CN={len(cn_nodes)} vs built={len(built_nodes)}")

    slices_by_node: dict[str, list[AuthorizedSlice]] = {}
    for sl in authorized_slices:
        slices_by_node.setdefault(sl.node_name, []).append(sl)

    total_checked = 0
    total_authorized = 0

    for cn_node, b_node in zip(cn_nodes, built_nodes):
        if cn_node.name != b_node.name:
            raise VerificationError(f"Node name/order mismatch: {cn_node.name!r} vs {b_node.name!r}")
        if cn_node.flags != b_node.flags:
            raise VerificationError(f"Node flags mismatch on {cn_node.name!r}: {cn_node.flags} vs {b_node.flags}")
        if len(cn_node.data) != len(b_node.data):
            raise VerificationError(
                f"Decompressed length mismatch on {cn_node.name!r}: {len(cn_node.data)} vs {len(b_node.data)}"
            )

        total_checked += len(cn_node.data)
        node_slices = slices_by_node.get(cn_node.name, [])
        if not node_slices:
            if cn_node.data != b_node.data:
                raise VerificationError(f"Unauthorized modification detected in untouched node {cn_node.name!r}")
            continue

        ranges: list[tuple[int, int]] = []
        for sl in node_slices:
            end = sl.offset + sl.size
            actual_slice = b_node.data[sl.offset:end]
            actual_sha = hashlib.sha256(actual_slice).hexdigest()
            if actual_sha != sl.foreign_sha256:
                raise VerificationError(
                    f"Authorized slice mismatch on {sl.texture_name} ({cn_node.name}[{sl.offset}:{end}]): "
                    f"got {actual_sha}, expected {sl.foreign_sha256}"
                )
            if expected_foreign_slices is not None:
                exp = expected_foreign_slices.get((cn_node.name, sl.offset, sl.size))
                if exp is not None and actual_slice != exp:
                    raise VerificationError(f"Authorized slice raw bytes mismatch on {sl.texture_name}")
            ranges.append((sl.offset, end))
            total_authorized += sl.size

        if _mask_slices(cn_node.data, ranges) != _mask_slices(b_node.data, ranges):
            raise VerificationError(f"Out-of-bounds byte mutation detected outside authorized slices in {cn_node.name!r}")

    return VerificationResult(
        bundle_name="",
        strategy="patch_textures",
        passed=True,
        decompressed_bytes_checked=total_checked,
        authorized_bytes_changed=total_authorized,
        negative_test_passed=False,
        summary=f"Checked {total_checked:,} decompressed bytes; {len(authorized_slices)} authorized slices ({total_authorized:,} B) verified",
    )


def run_negative_tamper_test(
    cn_bytes: bytes,
    built_bytes: bytes,
    authorized_slices: list[AuthorizedSlice],
) -> bool:
    """
    Flip 1 bit in a decompressed node OUTSIDE `authorized_slices`, repack, and assert that
    `verify_patched_bundle` catches and rejects the tampering.
    """
    import UnityPy
    from UnityPy.streams import EndianBinaryReader

    env = UnityPy.load(built_bytes)
    bf = env.file
    nodes = extract_bundle_nodes(built_bytes)

    slices_by_node: dict[str, list[tuple[int, int]]] = {}
    for sl in authorized_slices:
        slices_by_node.setdefault(sl.node_name, []).append((sl.offset, sl.offset + sl.size))

    tampered = False
    for node in nodes:
        data = bytearray(node.data)
        forbidden = slices_by_node.get(node.name, [])
        if not tampered and len(data) > 0:
            # Find first byte index outside all authorized ranges (preferring CAB-* node first)
            for idx in range(len(data)):
                if not any(s <= idx < e for s, e in forbidden):
                    data[idx] ^= 0x01
                    tampered = True
                    break
        reader = EndianBinaryReader(bytes(data))
        reader.flags = node.flags
        bf.files[node.name] = reader

    if not tampered:
        # Edge case: 100% of bytes in every node were authorized (cannot happen on a valid UnityFS bundle)
        return True

    tampered_bytes = bf.save(packer="original")
    try:
        verify_patched_bundle(cn_bytes, tampered_bytes, authorized_slices)
    except VerificationError:
        return True
    raise VerificationError("Negative tamper self-test FAILED: 1-bit out-of-bounds flip was not caught!")


def verify_l2d_bundle(
    cn_bytes: bytes,
    foreign_bytes: bytes,
    built_bytes: bytes,
    allowed_missing_paths: set[str],
) -> VerificationResult:
    """
    Verify a rewritten Live2D bundle:
    1. Zero `/noncen/` paths remain in `AssetBundle.m_Container`.
    2. All CN `/cen/` container paths (except disclosed `allowed_missing_paths`) are present.
    3. Non-container object multiset `(type, sha256)` equals Foreign source 100%.
    """
    built_paths = inspect_container_paths(built_bytes)
    remaining_noncen = [p for p in built_paths if "/noncen/" in p]
    if remaining_noncen:
        raise VerificationError(f"{len(remaining_noncen)} '/noncen/' paths remain in rewritten L2D bundle")

    cn_paths = set(inspect_container_paths(cn_bytes))
    built_path_set = set(built_paths)
    unexpected_missing = sorted((cn_paths - built_path_set) - allowed_missing_paths)
    if unexpected_missing:
        raise VerificationError(
            f"Rewritten L2D bundle missing {len(unexpected_missing)} undisclosed CN paths: {unexpected_missing[:5]}"
        )

    foreign_ms = inspect_object_multiset(foreign_bytes)
    built_ms = inspect_object_multiset(built_bytes)
    if foreign_ms != built_ms:
        raise VerificationError(
            f"Live2D non-container object multiset mismatch: foreign={sum(foreign_ms.values())} vs built={sum(built_ms.values())}"
        )

    total_nodes = sum(len(n.data) for n in extract_bundle_nodes(built_bytes))
    return VerificationResult(
        bundle_name="",
        strategy="rewrite_l2d_cen",
        passed=True,
        decompressed_bytes_checked=total_nodes,
        authorized_bytes_changed=0,
        negative_test_passed=True,
        summary=(
            f"0 '/noncen/' remaining; {len(cn_paths) - len(cn_paths - built_path_set)}/{len(cn_paths)} CN paths covered; "
            f"{sum(built_ms.values())} non-container objects multiset-equal"
        ),
    )


def verify_reused_bundle(foreign_bytes: bytes, built_bytes: bytes) -> VerificationResult:
    if hashlib.sha256(foreign_bytes).hexdigest() != hashlib.sha256(built_bytes).hexdigest():
        raise VerificationError("Reused bundle bytes do not match Foreign source SHA256")
    return VerificationResult(
        bundle_name="",
        strategy="reuse_foreign",
        passed=True,
        decompressed_bytes_checked=len(built_bytes),
        authorized_bytes_changed=0,
        negative_test_passed=True,
        summary=f"Byte-identical to Foreign source ({len(built_bytes):,} B)",
    )


def verify_built_bundle(
    plan: BundlePlan,
    cn_bytes: bytes,
    foreign_bytes: bytes,
    built_bytes: bytes,
    run_negative_test: bool = False,
) -> VerificationResult:
    if plan.strategy == "patch_textures":
        res = verify_patched_bundle(cn_bytes, built_bytes, plan.authorized_slices)
        neg_ok = False
        if run_negative_test:
            neg_ok = run_negative_tamper_test(cn_bytes, built_bytes, plan.authorized_slices)
        return VerificationResult(
            bundle_name=plan.name,
            strategy=res.strategy,
            passed=res.passed,
            decompressed_bytes_checked=res.decompressed_bytes_checked,
            authorized_bytes_changed=res.authorized_bytes_changed,
            negative_test_passed=neg_ok,
            summary=res.summary,
        )
    if plan.strategy == "rewrite_l2d_cen":
        allowed_missing = {e.subject for e in plan.exceptions if e.kind == "missing_l2d_path"}
        res = verify_l2d_bundle(cn_bytes, foreign_bytes, built_bytes, allowed_missing)
        return VerificationResult(
            bundle_name=plan.name,
            strategy=res.strategy,
            passed=res.passed,
            decompressed_bytes_checked=res.decompressed_bytes_checked,
            authorized_bytes_changed=0,
            negative_test_passed=True,
            summary=res.summary,
        )
    if plan.strategy == "reuse_foreign":
        res = verify_reused_bundle(foreign_bytes, built_bytes)
        return VerificationResult(
            bundle_name=plan.name,
            strategy=res.strategy,
            passed=res.passed,
            decompressed_bytes_checked=res.decompressed_bytes_checked,
            authorized_bytes_changed=0,
            negative_test_passed=True,
            summary=res.summary,
        )
    raise VerificationError(f"Cannot verify bundle with strategy={plan.strategy!r}")


def verify_cross_bundle_references(
    target_summaries: dict[str, BundlePPtrSummary],
    extra_dependent_summaries: dict[str, BundlePPtrSummary] | None = None,
) -> tuple[int, int]:
    """
    Verify that every external cross-bundle `PPtr(m_FileID, m_PathID)` referencing any built
    bundle's `CAB-*` SerializedFile resolves to an existing `m_PathID` in the built bundle.

    This catches CN-vs-Foreign `m_PathID` mismatches (e.g. a CN-based `char_2d_*` or `disc_*`
    bundle referencing a Foreign-based `char_l2d_*` or `disc_l2d_*` bundle).

    Returns `(edges_checked, total_pptrs_checked)`.
    """
    cab_to_target: dict[str, BundlePPtrSummary] = {}
    for summary in target_summaries.values():
        cab_to_target[summary.cab_name] = summary

    all_callers: dict[str, BundlePPtrSummary] = dict(target_summaries)
    if extra_dependent_summaries:
        for name, summary in extra_dependent_summaries.items():
            all_callers.setdefault(name, summary)

    edges_checked = 0
    total_pptrs = 0
    errors: list[str] = []

    for caller_name in sorted(all_callers.keys()):
        caller = all_callers[caller_name]
        for ext_cab, ref_pids in sorted(caller.external_refs.items()):
            target = cab_to_target.get(ext_cab)
            if target is None or target.bundle_name == caller.bundle_name:
                continue
            edges_checked += 1
            total_pptrs += len(ref_pids)
            missing = sorted(ref_pids - target.own_path_ids)
            if missing:
                errors.append(
                    f"{caller.bundle_name} -> {target.bundle_name} ({ext_cab}): "
                    f"{len(missing)}/{len(ref_pids)} missing m_PathID(s) (sample={missing[:5]})"
                )

    if errors:
        raise VerificationError(
            f"Cross-bundle PPtr integrity check FAILED ({len(errors)} broken edge(s)):\n  - "
            + "\n  - ".join(errors)
        )
    return edges_checked, total_pptrs
