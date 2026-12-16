"""Bounded-wait and slot safety tests without Unix-socket dependencies."""
from __future__ import annotations

import os
import random
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

REPO = os.environ.get("HERMES_REPO")
if not REPO:
    raise RuntimeError("HERMES_REPO must point to the hermes-egressd checkout")
sys.path.insert(0, REPO)
from egressd.core import Governor  # noqa: E402

SEED = int(os.environ.get("HERMES_TEST_SEED", "20261215"))


class MemoryAudit:
    def emit(self, *_args, **_kwargs):
        pass


class QueueCoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="l0-queue-core-")
        path = Path(self.temp.name) / "policy.yaml"
        path.write_text(yaml.safe_dump({
            "version": 1,
            "lease_s": 10,
            "breaker": {"window_s": 60, "trip_count": 100,
                        "base_s": 2, "max_s": 8, "jitter": 0},
            "buckets": {"one": {"rate_per_min": 60000, "burst": 200,
                                 "concurrency": 3, "daily": 1000},
                        "other": {"rate_per_min": 60000, "burst": 200,
                                  "concurrency": 1, "daily": 1000}},
            "domains": {},
        }), encoding="utf-8")
        self.gov = Governor(str(path), MemoryAudit(), seed=SEED)

    def tearDown(self):
        self.gov.shutdown()
        self.gov._reaper.join(timeout=2)
        self.gov.store.close()
        self.temp.cleanup()

    def test_wait_completion_and_timeout(self):
        held = self.gov.acquire("one", "hold")["permit"]["permit_id"]
        other_held = [self.gov.acquire("one", "hold")["permit"]["permit_id"]
                      for _ in range(2)]
        start = time.monotonic()
        with ThreadPoolExecutor(max_workers=1) as pool:
            waiting = pool.submit(self.gov.acquire, "one", "wait", 1.0)
            time.sleep(0.12)
            self.assertFalse(waiting.done())
            self.gov.complete(held, {"http_status": 200})
            granted = waiting.result(timeout=2)
        self.assertIn("permit", granted)
        self.assertGreaterEqual(time.monotonic() - start, 0.10)
        self.assertIn("permit", self.gov.acquire("other", "isolated"))
        denied = self.gov.acquire("one", "timeout", timeout_s=0.22)
        self.assertEqual(denied["deny"]["reason"], "no_slot")
        self.assertGreaterEqual(denied["deny"]["waited_s"], 0.20)
        self.assertEqual(self.gov.state_snapshot("one")["concurrency"]["in_use"], 3)
        for pid in other_held + [granted["permit"]["permit_id"]]:
            self.gov.complete(pid, {"http_status": 200})

    def test_seeded_parallel_arrivals_never_overgrant(self):
        rng = random.Random(SEED ^ 0xC0DE)
        total = 0
        for wave in range(8):
            delays = [rng.uniform(0, 0.005) for _ in range(12)]
            barrier = threading.Barrier(12)

            def attempt(item):
                index, delay = item
                barrier.wait(timeout=4)
                time.sleep(delay)
                result = self.gov.acquire("one", f"wave-{wave}-{index}")
                if "deny" in result:
                    return None, result["deny"]["reason"]
                pid = result["permit"]["permit_id"]
                in_use = self.gov.state_snapshot("one")["concurrency"]["in_use"]
                if in_use > 3:
                    raise AssertionError(f"seed={SEED} wave={wave} in_use={in_use}")
                time.sleep(0.03)
                self.gov.complete(pid, {"http_status": 200})
                return pid, None

            with ThreadPoolExecutor(max_workers=12) as pool:
                results = list(pool.map(attempt, enumerate(delays)))
            granted = [pid for pid, _ in results if pid]
            self.assertGreater(len(granted), 0)
            self.assertEqual(len(granted), len(set(granted)))
            self.assertTrue(all(reason == "no_slot" for pid, reason in results
                                if pid is None))
            total += len(granted)
            state = self.gov.state_snapshot("one")
            self.assertEqual(state["concurrency"]["in_use"], 0)
            self.assertEqual(state["daily"]["used"], total)
            self.assertEqual(state["counters"]["acquired"], total)


if __name__ == "__main__":
    unittest.main()
