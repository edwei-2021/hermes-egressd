"""G02/G03 pseudo-random, independent-model and metamorphic tests.

The 2,000-step comparison uses a debt oracle with exact rational arithmetic,
while Hermes receives the identical zero-timeout arrival sequence through its
public Governor method. There are no sleeps, external HTTP sites or guessed
wall-clock tolerances. The 100-request socket test checks a distinct boundary:
actual request framing, response uniqueness and daemon accounting.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import random
import tempfile
import unittest
import yaml

from h1test.spec_model import (AdmissionOracle, SpentCredit,
                               UnitVisitScheduler, assert_envelope,
                               random_arrivals)
from h1test.spec_support import candidate_policy
from h1test.support import Daemon, DirectGovernor

SEEDS = (0x1A05, 0xD2A7)


def preserve_failure(seed: int, step: int, recent: list[dict]) -> None:
    """Write a replayable failure outside both the kit and the target repo."""

    folder = os.environ.get("HERMES_FAILURE_DIR")
    if not folder:
        return
    destination = Path(folder)
    destination.mkdir(parents=True, exist_ok=True)
    (destination / f"seed-{seed:04x}-step-{step}.json").write_text(
        json.dumps({"seed": seed, "step": step, "last_actions": recent[-60:]},
                   indent=2), encoding="utf-8")


class RandomizedModelG02G03(unittest.TestCase):
    def test_two_thousand_arrivals_against_real_governor(self):
        for seed in SEEDS:
            with self.subTest(seed=f"0x{seed:x}"):
                rng = random.Random(seed)
                names = tuple(f"b{i}" for i in range(2 + rng.randrange(7)))
                p = candidate_policy(gate_rate=89, gate_burst=3,
                                     waiter_total=8, waiter_bucket=4,
                                     names=names)
                children = {}
                for name in names:
                    # Prime-ish rates avoid routinely landing on a floating
                    # point one-token boundary in the target implementation.
                    rate = rng.choice((73, 97, 137))
                    burst = rng.randrange(1, 5)
                    p["buckets"][name].update(rate_per_min=rate, burst=burst,
                                               concurrency=16, daily=100_000)
                    children[name] = SpentCredit(rate, burst)
                oracle = AdmissionOracle(SpentCredit(89, 3), children)
                recent: list[dict] = []
                previous_ms = 0
                with DirectGovernor(p) as target:
                    for step, at_ms, bucket in random_arrivals(seed, 2000, names):
                        target.clock.advance((at_ms - previous_ms) / 1000)
                        previous_ms = at_ms
                        expected = oracle.try_once(at_ms, bucket)
                        result = target.request(bucket)
                        observed = "permit" in result
                        recent.append({"step": step, "at_ms": at_ms,
                                       "bucket": bucket, "expected": expected,
                                       "observed": observed, "result": result})
                        if expected != observed:
                            preserve_failure(seed, step, recent)
                            self.fail(f"seed=0x{seed:x} step={step} at_ms={at_ms} "
                                      f"bucket={bucket}: expected={expected}, "
                                      f"observed={result}; trace={recent[-8:]}")
                assert_envelope([at_ms for at_ms, _ in oracle.accepted], 3, 89)

    def test_valid_reload_clamps_credit_and_invalid_reload_preserves_it(self):
        # Split a seeded arrival sequence at a policy boundary. The debt
        # model advances under the *old* rate, then clamps remaining credit
        # to the new burst. A rejected policy must not change either epoch
        # or the subsequent admission decisions.
        seed = 0xD2A7
        p = candidate_policy(gate_rate=89, gate_burst=4)
        for child in p["buckets"].values():
            child.update(rate_per_min=60000, burst=100,
                         concurrency=16, daily=100_000)
        oracle = AdmissionOracle(SpentCredit(89, 4),
                                 {name: SpentCredit(60000, 100)
                                  for name in ("a", "b")})
        previous = 0
        recent = []
        with DirectGovernor(p) as target:
            for step, at_ms, name in random_arrivals(seed, 300, ("a", "b")):
                target.clock.advance((at_ms - previous) / 1000)
                previous = at_ms
                if step == 100:
                    oracle.parent.advance(at_ms)
                    oracle.parent.reload(137, 2)
                    p["egress_gate"].update(rate_per_min=137, burst=2)
                    target.path.write_text(yaml.safe_dump(p), encoding="utf-8")
                    target.gov.reload_if_changed(force_audit=True)
                if step == 200:
                    # This is deliberately invalid. The daemon must retain
                    # the last valid policy and its waterline.
                    bad = dict(p)
                    bad["egress_gate"] = dict(p["egress_gate"], burst=0)
                    target.path.write_text(yaml.safe_dump(bad), encoding="utf-8")
                    target.gov.reload_if_changed(force_audit=True)
                expected = oracle.try_once(at_ms, name)
                result = target.request(name)
                observed = "permit" in result
                recent.append({"step": step, "at_ms": at_ms, "bucket": name,
                               "expected": expected, "observed": observed})
                if expected != observed:
                    preserve_failure(seed, step, recent)
                    self.fail(f"seed=0x{seed:x} reload step={step}: {recent[-8:]}")

    def test_scheduler_reference_has_notification_invariance(self):
        # The pure reference checks the full grant order. The real daemon's
        # timing-sensitive counterpart lives in test_scheduler_live.py.
        for seed in SEEDS:
            rng = random.Random(seed)
            reference = UnitVisitScheduler({"a": 3, "b": 1})
            transformed = UnitVisitScheduler({"a": 3, "b": 1})
            for i in range(64):
                for target in (reference, transformed):
                    target.enqueue("a", f"A{i}")
                    target.enqueue("b", f"B{i}")
            observed = []
            for _ in range(100):
                for _ in range(rng.randrange(0, 10)):
                    transformed.notify()
                a, b = reference.serve_one(), transformed.serve_one()
                self.assertEqual(a, b, f"seed=0x{seed:x}")
                observed.append(a[0])
            self.assertEqual(observed[:8], list("aaabaaab"))


class RealSocketRandomG12(unittest.TestCase):
    def test_fixed_seed_rpc_sequence_preserves_grant_counts(self):
        # Keep real-socket timing nondeterminism out of the oracle: generous
        # credit makes all 120 sequential requests eligible. This checks
        # framing, unique IDs and exactly one persisted grant per response.
        for seed in SEEDS:
            with self.subTest(seed=f"0x{seed:x}"):
                with tempfile.TemporaryDirectory(prefix="h1-rpc-random-") as directory:
                    p = candidate_policy(gate_rate=600000, gate_burst=160,
                                         waiter_total=4, waiter_bucket=2,
                                         names=("a", "b", "c"))
                    for bucket in p["buckets"].values():
                        bucket.update(rate_per_min=60000, burst=160,
                                      concurrency=8, daily=1000)
                    daemon = Daemon(Path(directory), p)
                    try:
                        rng = random.Random(seed)
                        seen = set()
                        for step in range(120):
                            name = rng.choice(("a", "b", "c"))
                            outcome = daemon.acquire(name, trace_id=f"{seed}-{step}")
                            self.assertIn("permit", outcome,
                                          f"seed=0x{seed:x} step={step}: {outcome}")
                            permit = outcome["permit"]["permit_id"]
                            self.assertNotIn(permit, seen)
                            seen.add(permit)
                            self.assertTrue(daemon.complete(permit)["ok"])
                        self.assertEqual(len(seen), 120)
                        self.assertEqual(sum(event["event"] == "acquire_ok"
                                             for event in daemon.audit()), 120)
                    finally:
                        daemon.close()

    def test_seeded_mixed_queue_load_has_one_terminal_result_per_request(self):
        # Here request arrival order is intentionally subject to OS thread
        # scheduling. The invariant oracle therefore checks totals, unique
        # permits and empty queues, rather than an invented response order.
        for seed in SEEDS:
            with self.subTest(seed=f"0x{seed:x}"):
                with tempfile.TemporaryDirectory(prefix="h1-queue-random-") as directory:
                    p = candidate_policy(gate_rate=1200, gate_burst=1,
                                         waiter_total=16, waiter_bucket=8,
                                         workers=40, connections=64)
                    daemon = Daemon(Path(directory), p)
                    try:
                        rng = random.Random(seed)
                        actions = [(rng.choice(("a", "b")),
                                    rng.choice((0.0, 0.05, 0.15)))
                                   for _ in range(100)]

                        def issue(index):
                            name, timeout = actions[index]
                            outcome = daemon.acquire(name, timeout_s=timeout,
                                                     trace_id=f"Q-{seed}-{index}")
                            if "permit" in outcome:
                                daemon.complete(outcome["permit"]["permit_id"])
                            return outcome

                        with ThreadPoolExecutor(max_workers=8) as pool:
                            outcomes = list(pool.map(issue, range(100)))
                        self.assertEqual(len(outcomes), 100)
                        self.assertTrue(all(("permit" in r) != ("deny" in r)
                                            for r in outcomes),
                                        f"seed=0x{seed:x}: {outcomes[:8]}")
                        ids = [r["permit"]["permit_id"] for r in outcomes
                               if "permit" in r]
                        self.assertEqual(len(ids), len(set(ids)))
                        self.assertEqual(daemon.result("gate_state")["waiters_total"], 0)
                        decisions = sum(e["event"] in ("acquire_ok", "acquire_deny")
                                        for e in daemon.audit())
                        self.assertEqual(decisions, 100, f"seed=0x{seed:x}")
                    finally:
                        daemon.close()


if __name__ == "__main__":
    unittest.main()
