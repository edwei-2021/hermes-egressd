"""Seeded request-credit conformance tests for the current Governor API."""
from __future__ import annotations

import os
import random
import sys
import tempfile
import time as real_time
import unittest
from pathlib import Path

import yaml

REPO = os.environ.get("HERMES_REPO")
if not REPO:
    raise RuntimeError("HERMES_REPO must point to the hermes-egressd checkout")
sys.path.insert(0, REPO)

import egressd.core as core  # noqa: E402

SEED = int(os.environ.get("HERMES_TEST_SEED", "20261215"))


class FakeClock:
    def __init__(self):
        self.now = 1000.0
        # Local noon avoids a day rollover during a short virtual trace.
        self.base_wall = real_time.mktime((2025, 1, 15, 12, 0, 0, 0, 0, -1))

    def monotonic(self):
        return self.now

    def time(self):
        return self.base_wall + self.now - 1000.0

    def strftime(self, fmt):
        return real_time.strftime(fmt, real_time.localtime(self.time()))

    def localtime(self):
        return real_time.localtime(self.time())

    def sleep(self, delay):
        self.advance(delay)

    def advance(self, delta):
        assert delta >= 0
        self.now += delta


class MemoryAudit:
    def __init__(self):
        self.records = []

    def emit(self, event, **fields):
        self.records.append((event, fields))


class LeakyCreditReference:
    """Independent debt formulation: one accepted request adds one credit."""
    def __init__(self, rate_per_second, burst, now):
        self.rate = rate_per_second
        self.capacity = burst
        self.debt = 0.0
        self.last = now

    def admit(self, now):
        self.debt = max(0.0, self.debt - (now - self.last) * self.rate)
        self.last = now
        if self.debt + 1.0 > self.capacity + 1e-9:
            return False
        self.debt += 1.0
        return True


class ShapingModelTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="l0-shaping-")
        self.clock = FakeClock()
        self.real_core_time = core.time
        core.time = self.clock
        self.governors = []

    def tearDown(self):
        for gov in self.governors:
            gov._reaper_stop.set()
            gov._reaper.join(timeout=2)
            gov.store.close()
        core.time = self.real_core_time
        self.temp.cleanup()

    def governor(self, buckets, lease_s=30, name="p"):
        path = Path(self.temp.name) / (name + ".yaml")
        path.write_text(yaml.safe_dump({
            "version": 1,
            "lease_s": lease_s,
            "breaker": {"window_s": 60, "trip_count": 100,
                        "base_s": 2, "max_s": 8, "jitter": 0},
            "buckets": buckets,
            "domains": {},
        }), encoding="utf-8")
        gov = core.Governor(str(path), MemoryAudit(), seed=SEED)
        self.governors.append(gov)
        return gov

    def test_cbr_regular_and_ubr_burst_profiles(self):
        # Workload names do not imply CBR/UBR product classes.
        gov = self.governor({"cbr": {"rate_per_min": 600, "burst": 2,
                                      "concurrency": 2, "daily": 100},
                             "ubr": {"rate_per_min": 600, "burst": 2,
                                      "concurrency": 2, "daily": 100}})
        for step in range(30):
            if step:
                self.clock.advance(0.11)  # Slightly slower than 10 requests/s.
            result = gov.acquire("cbr", "constant", timeout_s=0)
            self.assertIn("permit", result, f"seed={SEED} CBR step={step}")
            gov.complete(result["permit"]["permit_id"], {"http_status": 200})

        first = [gov.acquire("ubr", "burst", timeout_s=0) for _ in range(3)]
        self.assertIn("permit", first[0])
        self.assertIn("permit", first[1])
        self.assertEqual(first[2]["deny"]["reason"], "rate_exhausted")
        for item in first[:2]:
            gov.complete(item["permit"]["permit_id"], {"http_status": 200})
        self.clock.advance(0.25)
        second = [gov.acquire("ubr", "burst", timeout_s=0) for _ in range(3)]
        self.assertEqual(sum("permit" in x for x in second), 2)
        for item in second:
            if "permit" in item:
                gov.complete(item["permit"]["permit_id"], {"http_status": 200})

    def test_abr_irregular_arrivals_match_leaky_credit_reference(self):
        rates = {"a": (12, 2), "b": (30, 4)}
        gov = self.governor({name: {"rate_per_min": rpm, "burst": burst,
                                    "concurrency": 8, "daily": 1000}
                             for name, (rpm, burst) in rates.items()})
        models = {name: LeakyCreditReference(rpm / 60.0, burst, self.clock.now)
                  for name, (rpm, burst) in rates.items()}
        counts = {name: 0 for name in rates}
        rng = random.Random(SEED)
        for step in range(800):
            self.clock.advance(rng.uniform(0, 1.8))
            name = rng.choice(tuple(rates))
            expected = models[name].admit(self.clock.now)
            result = gov.acquire(name, "adaptive", timeout_s=0)
            self.assertEqual("permit" in result, expected,
                             f"seed={SEED} step={step} bucket={name} "
                             f"time={self.clock.now:.6f} debt={models[name].debt:.6f}")
            if expected:
                counts[name] += 1
                gov.complete(result["permit"]["permit_id"], {"http_status": 200})
            else:
                self.assertEqual(result["deny"]["reason"], "rate_exhausted")
            state = gov.state_snapshot(name)
            self.assertAlmostEqual(state["tokens"],
                                   rates[name][1] - models[name].debt,
                                   delta=0.002,
                                   msg=f"seed={SEED} step={step} bucket={name}")
            self.assertEqual(state["daily"]["used"], counts[name])

    def test_seeded_ubr_burst_trains_match_credit_reference(self):
        gov = self.governor({"burst-train": {"rate_per_min": 120,
                                              "burst": 5,
                                              "concurrency": 8,
                                              "daily": 1000}}, name="burst")
        model = LeakyCreditReference(2.0, 5, self.clock.now)
        rng = random.Random(SEED ^ 0xB17)
        accepted = 0
        for train in range(100):
            self.clock.advance(rng.uniform(0, 1.5))
            for index in range(rng.randint(1, 9)):
                expected = model.admit(self.clock.now)
                result = gov.acquire("burst-train", "best-effort", timeout_s=0)
                self.assertEqual("permit" in result, expected,
                                 f"seed={SEED} train={train} index={index}")
                if expected:
                    accepted += 1
                    gov.complete(result["permit"]["permit_id"],
                                 {"http_status": 200})
                else:
                    self.assertEqual(result["deny"]["reason"], "rate_exhausted")
            self.assertEqual(gov.state_snapshot("burst-train")["daily"]["used"],
                             accepted)

    def test_seeded_daily_quotas_are_bucket_local(self):
        limits = {"low": 7, "high": 11}
        gov = self.governor({name: {"rate_per_min": 60000,
                                    "burst": 100, "concurrency": 2,
                                    "daily": quota}
                             for name, quota in limits.items()}, name="daily")
        counts = {name: 0 for name in limits}
        rng = random.Random(SEED ^ 0xDA7)
        for step in range(100):
            name = rng.choice(tuple(limits))
            result = gov.acquire(name, "daily", timeout_s=0)
            if counts[name] < limits[name]:
                self.assertIn("permit", result, f"seed={SEED} step={step}")
                counts[name] += 1
                gov.complete(result["permit"]["permit_id"],
                             {"http_status": 200})
            else:
                self.assertEqual(result["deny"]["reason"], "daily_budget",
                                 f"seed={SEED} step={step}")
            self.assertEqual(gov.state_snapshot(name)["daily"]["used"], counts[name])

    def test_randomized_slots_lease_and_daily_accounting(self):
        gov = self.governor({"slots": {"rate_per_min": 60000, "burst": 100,
                                        "concurrency": 3, "daily": 500}},
                            lease_s=0.5, name="slots")
        rng = random.Random(SEED ^ 0xA51)
        active = {}  # permit ID -> virtual deadline
        acquired = expired = 0
        for step in range(300):
            self.clock.advance(rng.uniform(0.02, 0.19))
            for pid, deadline in list(active.items()):
                if deadline <= self.clock.now:
                    del active[pid]
                    expired += 1
            with gov._lock:
                gov._reap_all()
            if active and rng.random() < 0.45:
                pid = rng.choice(tuple(active))
                result = gov.complete(pid, {"http_status": 200})
                self.assertFalse(result["late"], f"seed={SEED} step={step}")
                del active[pid]
            else:
                result = gov.acquire("slots", "random", timeout_s=0)
                if len(active) < 3:
                    self.assertIn("permit", result, f"seed={SEED} step={step}")
                    pid = result["permit"]["permit_id"]
                    active[pid] = self.clock.now + 0.5
                    acquired += 1
                else:
                    self.assertEqual(result["deny"]["reason"], "no_slot",
                                     f"seed={SEED} step={step}")
            state = gov.state_snapshot("slots")
            self.assertEqual(state["concurrency"]["in_use"], len(active),
                             f"seed={SEED} step={step}")
            self.assertEqual(state["daily"]["used"], acquired)
            self.assertEqual(state["violations"], expired)


if __name__ == "__main__":
    unittest.main()
