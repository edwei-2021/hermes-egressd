"""Independent, deterministic request-credit reference model.

This model represents a token bucket as *debt*. An accepted one-credit request
adds 1 to debt; time repays debt at the configured refill rate. The SUT uses
remaining tokens, so comparing decisions checks the implementation through a
different state representation. No Hermes module is imported here.

The model deliberately covers admission only. A separate integration test
checks queue order, timeouts and journal recovery, which cannot be inferred
from a token bucket alone.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import random


@dataclass
class CreditDebt:
    rate_per_min: float
    burst: float
    last_s: float = 0.0
    debt: float = 0.0

    def __post_init__(self) -> None:
        if not (math.isfinite(self.rate_per_min) and self.rate_per_min > 0):
            raise ValueError("rate_per_min must be finite and positive")
        if not (math.isfinite(self.burst) and self.burst >= 1):
            raise ValueError("burst must be finite and at least one")

    def advance(self, now_s: float) -> None:
        """Advance only; a denied request must not create debt."""
        if now_s < self.last_s:
            raise ValueError("reference time must be monotonic")
        self.debt = max(0.0, self.debt - (now_s - self.last_s)
                        * self.rate_per_min / 60.0)
        self.last_s = now_s

    def can_admit(self) -> bool:
        return self.debt + 1.0 <= self.burst + 1e-9

    def commit(self) -> None:
        if not self.can_admit():
            raise AssertionError("reference commit without available credit")
        self.debt += 1.0


class GateReference:
    """Two-phase gate+child admission: commit both or neither.

    Local concurrency and daily quotas are modeled independently in the
    corresponding tests. All calls in this model are sequential one-credit
    attempts, which makes their oracle decisions fully deterministic.
    """

    def __init__(self, gate: CreditDebt, children: dict[str, CreditDebt]):
        self.gate = gate
        self.children = children
        self.accepted: list[tuple[float, str]] = []

    def attempt(self, now_s: float, bucket: str) -> bool:
        child = self.children[bucket]
        self.gate.advance(now_s)
        child.advance(now_s)
        allowed = self.gate.can_admit() and child.can_admit()
        if allowed:
            self.gate.commit()
            child.commit()
            self.accepted.append((now_s, bucket))
        return allowed


def arrival_trace(seed: int, steps: int = 600) -> list[tuple[float, str]]:
    """Fixed-seed irregular arrivals with occasional zero-gap bursts.

    The returned trace is generated separately from the reference model and
    remains reproducible on Python 3.10+ (Random's basic methods are stable
    for this use; retain the Python version with any failure report).
    """
    rng = random.Random(seed)
    now_s = 0.0
    trace = []
    for step in range(steps):
        now_s += 0.0 if step % 11 < 4 else rng.uniform(0.01, 1.2)
        trace.append((now_s, "a" if rng.random() < 0.55 else "b"))
    return trace


def compare_decisions(reference: GateReference,
                      sut_decision, trace: list[tuple[float, str]]) -> None:
    """Fail at the first differing decision, with a replayable trace index."""
    for step, (now_s, bucket) in enumerate(trace):
        expected = reference.attempt(now_s, bucket)
        observed = sut_decision(now_s, bucket)
        if type(observed) is not bool or expected != observed:
            raise AssertionError(
                f"step={step}, t={now_s:.9f}, bucket={bucket}: "
                f"reference={expected}, observed={observed}")
