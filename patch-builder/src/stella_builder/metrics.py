"""Per-platform CDN payload accounting for a single sync, shared by its workers."""
from __future__ import annotations

from collections import Counter, defaultdict
import threading

from .manifest import ResolvedAssetState


class TransferStats:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[str, Counter] = defaultdict(Counter)
        self._producer: dict[str, str] = {}
        self._seen: set[tuple[str, str]] = set()

    def download(self, platform: str, size: int, seconds: float) -> None:
        with self._lock:
            counts = self._counts[platform]
            counts["download_bytes"] += size
            counts["download_s"] += seconds
            counts["downloads"] += 1

    def delta(self, platform: str, seconds: float, count: int = 1, *, chains: int = 0) -> None:
        with self._lock:
            self._counts[platform]["delta_s"] += seconds
            self._counts[platform]["deltas"] += count
            if chains:
                self._counts[platform]["native_batches"] += 1
                self._counts[platform]["native_chains"] += chains

    def lookup(self, platform: str, kind: str, digest: str, hit: bool, size: int) -> None:
        with self._lock:
            counts = self._counts[platform]
            counts[kind + "_lookups"] += 1
            if not hit:
                self._producer.setdefault(digest, platform)
                return
            counts[kind + "_hits"] += 1
            # Count a given object once per platform even if several callers ask for it.
            key = (platform, digest)
            if key in self._seen or self._producer.get(digest) == platform:
                return
            self._seen.add(key)
            counts["saved_bytes"] += size
            if digest in self._producer:
                counts["cross_platform_bytes"] += size

    def snapshot(self, platform: str) -> Counter:
        with self._lock:
            return self._counts[platform].copy()

    def summary(self, platform: str, preflight_bytes: int = 0) -> str:
        counts = self.snapshot(platform)

        def rate(kind: str) -> str:
            hits, total = counts[kind + "_hits"], counts[kind + "_lookups"]
            return f"{hits}/{total} ({hits / total:.1%})" if total else "n/a"

        total_bytes = counts["download_bytes"] + preflight_bytes
        return (
            f"download_bytes={total_bytes} ({total_bytes / 2**20:.2f} MiB) "
            f"(preflight={preflight_bytes / 2**20:.2f} MiB, build_files={counts['downloads']}) "
            f"raw_hits={rate('raw')} resolved_hits={rate('resolved')} "
            f"saved_est={counts['saved_bytes'] / 2**20:.2f} MiB "
            f"cross_platform_est={counts['cross_platform_bytes'] / 2**20:.2f} MiB "
            f"download_worker_s={counts['download_s']:.2f} "
            f"bsdiff_worker_s={counts['delta_s']:.2f} ({counts['deltas']} patches) "
            f"native_batches={counts['native_batches']} native_chains={counts['native_chains']}"
        )


def source_size(state: ResolvedAssetState) -> int:
    """Estimated cold download: base plus diffs, or last full replacement plus diffs."""
    steps = state.patch_steps
    base = state.base_entry if not steps or steps[0].op != "N" else None
    return (base.size if base else 0) + sum(step.patch_size for step in steps if step.op != "D")
