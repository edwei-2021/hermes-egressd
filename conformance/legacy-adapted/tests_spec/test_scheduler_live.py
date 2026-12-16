"""G03/G04 real-daemon weighted order and no-progress regression tests.

The setup first drains a very slow gate, waits until all requests are queued,
then hot reloads a faster rate. This eliminates the common fairness-test bug
in which the first arrivals receive direct permits before both queues exist.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import time
import unittest

from h1test.spec_support import (candidate_policy, wait_until, waiters,
                                 write_policy)
from h1test.support import Daemon


class RealSchedulerG03G04(unittest.TestCase):
    def test_saturated_three_to_one_first_eight_grants(self):
        with tempfile.TemporaryDirectory(prefix="h1-g03-") as directory:
            p = candidate_policy(gate_rate=1, gate_burst=1,
                                 waiter_total=12, waiter_bucket=8,
                                 workers=36)
            p["buckets"]["a"]["gate_weight"] = 3
            p["buckets"]["b"]["gate_weight"] = 1
            daemon = Daemon(Path(directory), p)
            try:
                first = daemon.acquire("a")["permit"]["permit_id"]
                daemon.complete(first)  # gate empty; both queues can now fill

                def request(bucket, index):
                    outcome = daemon.acquire(bucket, timeout_s=8,
                                             trace_id=f"ordered-{bucket}-{index}")
                    if "permit" in outcome:
                        daemon.complete(outcome["permit"]["permit_id"])
                    return outcome

                with ThreadPoolExecutor(max_workers=10) as pool:
                    pending = [pool.submit(request, "a", i) for i in range(6)]
                    pending += [pool.submit(request, "b", i) for i in range(4)]
                    wait_until(lambda: waiters(daemon) == 10, timeout=3,
                               label="six A and four B waiters")
                    # Reload retains surviving waiters and resets the cursor
                    # before sorted bucket A. At 600/min, ten grants fit in 1s.
                    new_policy = candidate_policy(gate_rate=600, gate_burst=1,
                                                  waiter_total=12, waiter_bucket=8,
                                                  workers=36)
                    new_policy["buckets"]["a"]["gate_weight"] = 3
                    new_policy["buckets"]["b"]["gate_weight"] = 1
                    write_policy(daemon.policy_file, new_policy)
                    daemon.acquire("b", timeout_s=0)  # trigger mtime check
                    wait_until(lambda: daemon.result("gate_state")["epoch"] == 2,
                               label="reload epoch 2")
                    results = [task.result(timeout=8) for task in pending]
                self.assertTrue(all("permit" in x for x in results), results)
                sequence = [event["bucket"] for event in daemon.audit()
                            if event["event"] == "acquire_ok"
                            and str(event.get("trace_id") or "").startswith("ordered-")]
                self.assertEqual(sequence[:8], list("aaabaaab"), sequence)
            finally:
                daemon.close()

    def test_global_credit_with_locally_full_slot_does_not_spin(self):
        with tempfile.TemporaryDirectory(prefix="h1-g04-") as directory:
            p = candidate_policy(gate_rate=600, gate_burst=2)
            p["buckets"]["a"]["concurrency"] = 1
            daemon = Daemon(Path(directory), p)
            try:
                held = daemon.acquire("a")["permit"]["permit_id"]
                # A is locally ineligible due to its occupied slot, while a
                # global token remains. A scheduler that waits for a token
                # already available would spin or hold the governor lock.
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pending = pool.submit(daemon.acquire, "a", 1.5, "blocked-A")
                    wait_until(lambda: waiters(daemon) == 1, label="blocked A")
                    started = time.monotonic()
                    for _ in range(30):
                        self.assertIn("api_version", daemon.result("health"))
                    self.assertLess(time.monotonic() - started, 2)
                    daemon.complete(held)
                    granted = pending.result(timeout=2)
                    self.assertIn("permit", granted, granted)
                    daemon.complete(granted["permit"]["permit_id"])
            finally:
                daemon.close()


if __name__ == "__main__":
    unittest.main()
