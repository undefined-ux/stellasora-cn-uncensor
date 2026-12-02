from __future__ import annotations

import pytest

from stella_builder.surgical_delta import apply_sspatch1, build_sspatch1


def test_sspatch1_roundtrip_and_tamper_detection() -> None:
    src = b"HEADER" + (b"0123456789ABCDEF" * 500) + b"TAIL"
    # Modify a small middle slice and shrink another region
    dst = b"NEW_HDR" + src[6:4000] + b"PATCHED_TEXTURE_SLICE" + src[4100:7500] + b"NEW_TAIL"

    patch = build_sspatch1(src, dst)
    assert len(patch) < 400  # tiny compressed patch compared to ~8KB payload
    assert apply_sspatch1(src, patch) == dst

    with pytest.raises(ValueError, match="source MD5 mismatch"):
        apply_sspatch1(b"X" + src[1:], patch)

    corrupted = bytearray(patch)
    corrupted[32] ^= 0xFF
    with pytest.raises(ValueError, match="target MD5 mismatch"):
        apply_sspatch1(src, bytes(corrupted))
