"""Bounded-window checker for a continuously backlogged weighted trace.

The caller must ensure that every bucket has eligible pending demand during
the observed interval. Otherwise local quotas/slots can legitimately change
the available shares, and the checker must not be used.
"""
from __future__ import annotations


def check_weighted_window(grants: list[str], weights: dict[str, int],
                          *, start: int, length: int,
                          tolerance: int = 1) -> dict[str, int]:
    if any(w <= 0 for w in weights.values()) or not weights:
        raise ValueError("weights must be positive")
    window = grants[start:start + length]
    if len(window) != length:
        raise AssertionError(f"need {length} grants at offset {start}, got {len(window)}")
    if any(bucket not in weights for bucket in window):
        raise AssertionError("unknown bucket in grant trace")
    counts = {bucket: window.count(bucket) for bucket in weights}
    total = sum(weights.values())
    for bucket, weight in weights.items():
        ideal = length * weight / total
        if abs(counts[bucket] - ideal) > tolerance:
            raise AssertionError(
                f"bucket={bucket}, grants={counts[bucket]}, ideal={ideal:.2f}, "
                f"window={window}")
    return counts
