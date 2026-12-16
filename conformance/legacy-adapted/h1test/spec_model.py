"""Independent, exact-arithmetic H1-05 reference models (獨立參考模型).

No production module is imported here. The gate model uses *spent credit*
instead of Hermes' remaining-token representation; the weighted model uses a
tiny explicit visit automaton. This separation makes agreement meaningful.
All times are integer milliseconds and Fraction avoids rounding an expected
decision at an exact one-token boundary.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from fractions import Fraction
import random


@dataclass
class SpentCredit:
    """Debt in permit units; an accepted request adds exactly one unit.

    A full bucket has debt zero; the maximum allowed debt is `burst`. This is
    algebraically equivalent to a token bucket while sharing no implementation
    state or refill routine with the daemon under test.
    """

    rate_per_min: int
    burst: int
    at_ms: int = 0
    debt: Fraction = Fraction(0)

    def advance(self, at_ms: int) -> None:
        if at_ms < self.at_ms:
            raise ValueError("reference clock moved backward")
        recovered = Fraction(self.rate_per_min * (at_ms - self.at_ms), 60_000)
        self.debt = max(Fraction(0), self.debt - recovered)
        self.at_ms = at_ms

    def can_grant(self) -> bool:
        return self.debt + 1 <= self.burst

    def grant(self) -> None:
        if not self.can_grant():
            raise AssertionError("oracle overgrant")
        self.debt += 1

    def reload(self, rate_per_min: int, burst: int) -> None:
        """Clamp the remaining waterline after the old rate was refilled."""
        remaining = max(Fraction(0), min(Fraction(burst), self.burst - self.debt))
        self.rate_per_min, self.burst = rate_per_min, burst
        self.debt = Fraction(burst) - remaining


@dataclass
class AdmissionOracle:
    """Two independent layers: no parent debit after a child denial."""

    parent: SpentCredit
    children: dict[str, SpentCredit]
    accepted: list[tuple[int, str]] = field(default_factory=list)

    def try_once(self, at_ms: int, bucket: str) -> bool:
        child = self.children[bucket]
        self.parent.advance(at_ms)
        child.advance(at_ms)
        if not self.parent.can_grant() or not child.can_grant():
            return False
        self.parent.grant()
        child.grant()
        self.accepted.append((at_ms, bucket))
        return True


class UnitVisitScheduler:
    """Small pure model of the specified unit-cost DRR grant order.

    It is deliberately not an adapter around Governor. `serve_one` models
    one newly available global token; redundant `notify` has no effect.
    Local ineligibility discards a visit's unused quantum as the proposal says.
    """

    def __init__(self, weights: dict[str, int]):
        self.names = sorted(weights)
        self.weights = weights
        self.queues = {name: deque() for name in self.names}
        self.cursor = len(self.names) - 1  # first visit is the first sorted name
        self.active: str | None = None
        self.left = 0

    def enqueue(self, name: str, waiter_id: str) -> None:
        self.queues[name].append(waiter_id)

    def notify(self) -> None:
        """A spurious notification must never mint another quantum."""

    def serve_one(self, eligible: dict[str, bool] | None = None):
        eligible = eligible or {name: True for name in self.names}
        visited: set[str] = set()
        while len(visited) < len(self.names):
            if self.active is None:
                found = None
                for offset in range(1, len(self.names) + 1):
                    index = (self.cursor + offset) % len(self.names)
                    name = self.names[index]
                    if name not in visited and self.queues[name]:
                        found = name
                        break
                if found is None:
                    return None
                self.active = found
                self.left = self.weights[found]
            name = self.active
            if not self.queues[name] or not eligible[name]:
                visited.add(name)
                self.left = 0
                self.cursor = self.names.index(name)
                self.active = None
                continue
            waiter = self.queues[name].popleft()
            self.left -= 1
            if self.left == 0 or not self.queues[name] or not eligible[name]:
                self.left = 0
                self.cursor = self.names.index(name)
                self.active = None
            return name, waiter
        return None


def assert_envelope(events: list[int], burst: int, rate_per_min: int) -> None:
    """Check *every* nonempty contiguous event window, not only prefixes.

    If `n` grants happen between first and last event times, the bucket
    envelope allows at most `B + r * elapsed`. Fraction keeps the comparison
    exact even when the boundary is very close to one whole permit.
    """

    for i, start in enumerate(events):
        for j in range(i, len(events)):
            limit = Fraction(burst) + Fraction(rate_per_min * (events[j] - start), 60_000)
            if j - i + 1 > limit:
                raise AssertionError(f"overgrant window={i}:{j} count={j-i+1} limit={limit}")


def random_arrivals(seed: int, steps: int, buckets: tuple[str, ...]):
    """Stable pseudo-random actions; the seed and step are failure coordinates."""

    rng = random.Random(seed)
    at_ms = 0
    for step in range(steps):
        # Include genuine zero-gap bursts as well as gaps beyond a refill.
        at_ms += 0 if step % 13 < 4 else rng.randrange(1, 601)
        yield step, at_ms, buckets[rng.randrange(len(buckets))]
