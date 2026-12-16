"""G01, G02, G05, G06 and G07 public-contract tests over real UDS RPC.

These tests intentionally fail on the current specification-only repository.
They never use an external network endpoint and do not modify the checkout.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import socket
import tempfile
import time
import unittest

from h1test.spec_support import (candidate_policy, start_invalid,
                                 wait_until, waiters)
from h1test.support import Daemon


class PolicyAndStateG01(unittest.TestCase):
    def test_invalid_types_and_resource_cross_constraint_exit_two(self):
        # Each case is a new process, so a policy failure cannot be hidden by
        # an earlier loaded-good policy in the same daemon.
        with tempfile.TemporaryDirectory(prefix="h1-g01-") as directory:
            root = Path(directory)
            bad_weight = candidate_policy()
            bad_weight["buckets"]["a"]["gate_weight"] = 1.0
            unquoted = candidate_policy()
            unquoted["buckets"][591] = unquoted["buckets"].pop("a")
            underprovisioned = candidate_policy()
            underprovisioned["server"]["max_workers"] = 27  # 4 + 24 = 28
            missing_state = candidate_policy()
            bad_bool = candidate_policy()
            bad_bool["egress_gate"]["rate_per_min"] = True
            bad_nan = candidate_policy()
            bad_nan["egress_gate"]["rate_per_min"] = float("nan")
            bad_inf = candidate_policy()
            bad_inf["egress_gate"]["rate_per_min"] = float("inf")
            bad_burst = candidate_policy()
            bad_burst["egress_gate"]["burst"] = 1.0
            bad_count = candidate_policy()
            bad_count["egress_gate"]["max_waiters_total"] = 4.0
            bad_unknown = candidate_policy()
            bad_unknown["egress_gate"]["ignored_key"] = 1
            invalid = (bad_weight, unquoted, underprovisioned, bad_bool,
                       bad_nan, bad_inf, bad_burst, bad_count, bad_unknown)
            for index, value in enumerate(invalid):
                with self.subTest(index=index):
                    code, detail = start_invalid(root / str(index), value)
                    self.assertEqual(code, 2, detail)
            code, detail = start_invalid(root / "no-state", missing_state,
                                         state_dir="")
            self.assertEqual(code, 2, detail)

    def test_gate_state_has_complete_enabled_shape(self):
        with tempfile.TemporaryDirectory(prefix="h1-g01-state-") as directory:
            daemon = Daemon(Path(directory), candidate_policy())
            try:
                state = daemon.result("gate_state")  # data socket, params={}
                for key in ("enabled", "epoch", "rate_per_min", "burst", "tokens",
                            "denied", "waiters_total", "waiters", "cursor_bucket",
                            "active_visit", "journal_ok"):
                    self.assertIn(key, state, key)
                self.assertIs(state["enabled"], True)
                self.assertEqual(state["epoch"], 1)
                self.assertEqual(state["waiters_total"], 0)
                self.assertEqual(daemon.result("health")["api_version"], "l0.2")
            finally:
                daemon.close()


class CreditAndQueueG02G05G06(unittest.TestCase):
    def test_shared_burst_and_denial_does_not_undo_prior_permits(self):
        with tempfile.TemporaryDirectory(prefix="h1-g02-") as directory:
            daemon = Daemon(Path(directory), candidate_policy(gate_burst=2))
            try:
                first = daemon.acquire("a")["permit"]["permit_id"]
                second = daemon.acquire("b")["permit"]["permit_id"]
                denied = daemon.acquire("a")["deny"]
                self.assertEqual(denied["reason"], "global_rate_exhausted")
                self.assertGreater(denied["retry_after_s"], 0)
                self.assertEqual(daemon.result("gate_state")["tokens"] < 1, True)
                daemon.complete(first)
                daemon.complete(second)
                self.assertEqual(daemon.acquire("b")["deny"]["reason"],
                                 "global_rate_exhausted")
            finally:
                daemon.close()

    def test_non_head_short_deadline_and_same_bucket_priority(self):
        # W2 has a shorter deadline than the earlier W1. Both wait in the
        # same FIFO, so looking only at the head's timeout would be wrong.
        with tempfile.TemporaryDirectory(prefix="h1-g05-") as directory:
            daemon = Daemon(Path(directory), candidate_policy())
            try:
                initial = daemon.acquire("a")["permit"]["permit_id"]
                daemon.complete(initial)
                with ThreadPoolExecutor(max_workers=2) as pool:
                    w1 = pool.submit(daemon.acquire, "a", 2.0, "W1")
                    wait_until(lambda: waiters(daemon) == 1, label="W1 enqueued")
                    # A zero-timeout newcomer may not bypass W1 even though
                    # the parent gate currently has no full token.
                    self.assertEqual(daemon.acquire("a")["deny"]["reason"],
                                     "queued_ahead")
                    began = time.monotonic()
                    w2 = pool.submit(daemon.acquire, "a", 0.15, "W2")
                    self.assertEqual(w2.result(timeout=1)["deny"]["reason"],
                                     "wait_timeout")
                    self.assertLess(time.monotonic() - began, 0.8)
                    self.assertFalse(w1.done())
                    self.assertEqual(waiters(daemon), 1)
                    self.assertEqual(w1.result(timeout=3)["deny"]["reason"],
                                     "wait_timeout")
                self.assertEqual(waiters(daemon), 0)
            finally:
                daemon.close()

    def test_total_queue_full_is_reachable_before_server_overload(self):
        # The +8 acquire worker reserve must let a parsed extra request reach
        # the governor and get its *business* queue_full response.
        with tempfile.TemporaryDirectory(prefix="h1-g06-") as directory:
            p = candidate_policy(waiter_total=2, waiter_bucket=2,
                                 names=("a", "b", "c"))
            daemon = Daemon(Path(directory), p)
            try:
                first = daemon.acquire("a")["permit"]["permit_id"]
                daemon.complete(first)
                with ThreadPoolExecutor(max_workers=2) as pool:
                    a = pool.submit(daemon.acquire, "a", 2.0, "queue-A")
                    b = pool.submit(daemon.acquire, "b", 2.0, "queue-B")
                    wait_until(lambda: waiters(daemon) == 2, label="two waiters")
                    extra = daemon.acquire("c", timeout_s=0.5)
                    self.assertEqual(extra["deny"]["reason"], "queue_full")
                    self.assertEqual(extra["deny"]["retry_after_s"], 0.5)
                    self.assertEqual(a.result(timeout=3)["deny"]["reason"],
                                     "wait_timeout")
                    self.assertEqual(b.result(timeout=3)["deny"]["reason"],
                                     "wait_timeout")
            finally:
                daemon.close()


class BoundedServerG07(unittest.TestCase):
    def test_idle_connections_do_not_consume_all_method_workers(self):
        # A black-box capacity check: 300 accepted but idle sockets stay in
        # the bounded parser. A previously issued permit must still complete.
        with tempfile.TemporaryDirectory(prefix="h1-g07-") as directory:
            p = candidate_policy(gate_burst=2, connections=640)
            daemon = Daemon(Path(directory), p)
            idle = []
            try:
                permit = daemon.acquire("a")["permit"]["permit_id"]
                for _ in range(300):
                    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    sock.settimeout(2)
                    sock.connect(daemon.sock)
                    idle.append(sock)
                started = time.monotonic()
                self.assertTrue(daemon.complete(permit)["ok"])
                self.assertLess(time.monotonic() - started, 2)
                # /proc is optional on non-Linux test machines. A finite
                # upper bound is still checked through the live RPC above.
                tasks = Path(f"/proc/{daemon.proc.pid}/task")
                if tasks.exists():
                    self.assertLessEqual(len(list(tasks.iterdir())),
                                         p["server"]["max_workers"] + 8)
            finally:
                for sock in idle:
                    sock.close()
                daemon.close()

    def test_oversized_state_response_is_bounded(self):
        # A small legal response limit should not allow unbounded per-client
        # buffering. 64 live permits make the ordinary state reply larger
        # than 4 KiB, but a compact protocol error still fits.
        with tempfile.TemporaryDirectory(prefix="h1-large-state-") as directory:
            p = candidate_policy(gate_rate=600000, gate_burst=100)
            p["server"]["max_response_bytes"] = 4096
            for bucket in p["buckets"].values():
                bucket.update(burst=100, concurrency=32, daily=1000)
            daemon = Daemon(Path(directory), p)
            issued = []
            try:
                for name in ("a", "b"):
                    for _ in range(32):
                        issued.append(daemon.acquire(name)["permit"]["permit_id"])
                response = daemon.rpc("state", {})
                self.assertEqual(response["error"]["code"], "response_too_large")
            finally:
                for permit in issued:
                    try:
                        daemon.complete(permit)
                    except (AssertionError, OSError):
                        pass
                daemon.close()


if __name__ == "__main__":
    unittest.main()
