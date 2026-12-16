"""Real Unix-socket tests for the existing bounded-wait acquire API."""
from __future__ import annotations

import json
import os
import random
import socket
import subprocess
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
SEED = int(os.environ.get("HERMES_TEST_SEED", "20261215"))


def policy(concurrency=3, daily=500):
    return {
        "version": 1,
        "lease_s": 10,
        "breaker": {"window_s": 60, "trip_count": 100,
                    "base_s": 2, "max_s": 8, "jitter": 0},
        "buckets": {
            "one": {"rate_per_min": 60000, "burst": 300,
                    "concurrency": concurrency, "daily": daily},
            "other": {"rate_per_min": 60000, "burst": 300,
                      "concurrency": 2, "daily": daily},
        },
        "domains": {},
    }


class Daemon:
    def __init__(self, configuration):
        self.temp = tempfile.TemporaryDirectory(
            prefix="h-l0-q-", dir=os.environ.get("HERMES_TEST_TMPDIR"))
        root = Path(self.temp.name)
        self.sock = str(root / "s.sock")
        self.admin = self.sock + ".admin"
        self.audit_path = root / "audit.jsonl"
        pol = root / "policy.yaml"
        pol.write_text(yaml.safe_dump(configuration), encoding="utf-8")
        env = dict(os.environ, PYTHONPATH=REPO + os.pathsep + os.environ.get("PYTHONPATH", ""))
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "egressd", "--socket", self.sock,
             "--policy", str(pol), "--audit", str(self.audit_path),
             "--state-dir", str(root / "state"), "--seed", str(SEED)],
            cwd=REPO, env=env, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, text=True)
        for _ in range(160):
            if self.proc.poll() is not None:
                error = self.proc.stderr.read()
                code = self.proc.returncode
                self.close()
                raise AssertionError(f"daemon exit={code}: {error}")
            if os.path.exists(self.sock):
                try:
                    self.result("health")
                    break
                except (OSError, ValueError, KeyError):
                    pass
            time.sleep(0.05)
        else:
            self.close()
            raise AssertionError("daemon did not become ready within 8 seconds")

    def rpc(self, method, params=None, admin=False):
        path = self.admin if admin else self.sock
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(5)
            client.connect(path)
            client.sendall((json.dumps({"id": 1, "method": method,
                                        "params": params or {}}) + "\n").encode())
            data = bytearray()
            while not data.endswith(b"\n"):
                chunk = client.recv(65536)
                if not chunk:
                    raise AssertionError(f"daemon closed connection during {method}")
                data.extend(chunk)
        return json.loads(data)

    def result(self, method, params=None, admin=False):
        msg = self.rpc(method, params, admin)
        if "result" not in msg:
            raise AssertionError(f"{method} returned {msg}")
        return msg["result"]

    def acquire(self, bucket="one", timeout_s=0, trace_id=None):
        return self.result("acquire", {"bucket": bucket, "op": "queue-test",
                                       "timeout_s": timeout_s, "trace_id": trace_id})

    def complete(self, pid):
        return self.result("complete", {"permit_id": pid,
                                         "outcome": {"http_status": 200}})

    def audit(self):
        with self.audit_path.open(encoding="utf-8") as stream:
            return [json.loads(line) for line in stream if line.strip()]

    def close(self):
        if self.proc.poll() is None:
            try:
                self.result("shutdown", admin=True)
                self.proc.wait(timeout=5)
            except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self.proc.stderr:
            self.proc.stderr.close()
        self.temp.cleanup()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


class QueueRpcTests(unittest.TestCase):
    def test_simultaneous_callers_never_exceed_slots(self):
        with Daemon(policy(concurrency=3)) as d:
            barrier = threading.Barrier(16)

            def attempt(index):
                barrier.wait(timeout=4)
                return d.acquire(trace_id=f"seed-{SEED}-thread-{index}")

            with ThreadPoolExecutor(max_workers=16) as pool:
                results = list(pool.map(attempt, range(16)))
            permits = [r["permit"]["permit_id"] for r in results if "permit" in r]
            denies = [r["deny"]["reason"] for r in results if "deny" in r]
            self.assertEqual(len(permits), 3, f"seed={SEED} results={results}")
            self.assertEqual(len(set(permits)), 3)
            self.assertEqual(denies, ["no_slot"] * 13)
            self.assertEqual(d.result("state", {"bucket": "one"})
                             ["concurrency"]["in_use"], 3)
            for pid in permits:
                d.complete(pid)
            self.assertEqual(d.result("state", {"bucket": "one"})
                             ["concurrency"]["in_use"], 0)

    def test_waiter_wakes_after_complete(self):
        with Daemon(policy(concurrency=1)) as d:
            held = d.acquire()["permit"]["permit_id"]
            with ThreadPoolExecutor(max_workers=1) as pool:
                start = time.monotonic()
                waiter = pool.submit(d.acquire, "one", 1.5)
                time.sleep(0.15)
                self.assertFalse(waiter.done())
                d.complete(held)
                result = waiter.result(timeout=3)
            elapsed = time.monotonic() - start
            self.assertIn("permit", result)
            self.assertGreaterEqual(elapsed, 0.13)
            self.assertLess(elapsed, 1.5)
            d.complete(result["permit"]["permit_id"])
            self.assertEqual(d.result("state", {"bucket": "one"})
                             ["concurrency"]["in_use"], 0)

    def test_timeout_releases_waiter_without_phantom_permit(self):
        with Daemon(policy(concurrency=1)) as d:
            held = d.acquire()["permit"]["permit_id"]
            result = d.acquire(timeout_s=0.25)
            self.assertEqual(result["deny"]["reason"], "no_slot")
            self.assertGreaterEqual(result["deny"]["waited_s"], 0.20)
            self.assertLess(result["deny"]["waited_s"], 1.0)
            self.assertEqual(d.result("state", {"bucket": "one"})
                             ["outstanding"], [held])
            d.complete(held)
            self.assertEqual(d.result("state", {"bucket": "one"})
                             ["outstanding"], [])

    def test_saturated_bucket_does_not_block_another_bucket(self):
        with Daemon(policy(concurrency=1)) as d:
            held = d.acquire()["permit"]["permit_id"]
            with ThreadPoolExecutor(max_workers=1) as pool:
                waiting = pool.submit(d.acquire, "one", 0.45)
                time.sleep(0.10)
                self.assertFalse(waiting.done())
                start = time.monotonic()
                other = d.acquire(bucket="other")
                self.assertIn("permit", other)
                self.assertLess(time.monotonic() - start, 1.0)
                d.complete(other["permit"]["permit_id"])
                self.assertEqual(waiting.result(timeout=2)["deny"]["reason"],
                                 "no_slot")
            d.complete(held)

    def test_seeded_parallel_waves_preserve_safety(self):
        with Daemon(policy(concurrency=4, daily=100)) as d:
            rng = random.Random(SEED ^ 0xCBA)
            seen = set()
            for wave in range(8):
                delays = [rng.uniform(0, 0.006) for _ in range(10)]

                def attempt(item):
                    index, delay = item
                    time.sleep(delay)
                    result = d.acquire(trace_id=f"seed-{SEED}-w{wave}-i{index}")
                    if "deny" in result:
                        return None, result["deny"]["reason"]
                    pid = result["permit"]["permit_id"]
                    time.sleep(0.01)
                    d.complete(pid)
                    return pid, None

                with ThreadPoolExecutor(max_workers=10) as pool:
                    outcomes = list(pool.map(attempt, enumerate(delays)))
                for pid, reason in outcomes:
                    if pid is None:
                        self.assertEqual(reason, "no_slot", f"seed={SEED} wave={wave}")
                    else:
                        self.assertNotIn(pid, seen)
                        seen.add(pid)
                state = d.result("state", {"bucket": "one"})
                self.assertEqual(state["concurrency"]["in_use"], 0)
                self.assertLessEqual(state["daily"]["used"], 100)
                self.assertEqual(state["counters"]["acquired"], len(seen))
            audit_grants = [x for x in d.audit() if x["event"] == "acquire_ok"
                            and x.get("bucket") == "one"]
            self.assertEqual(len(audit_grants), len(seen))


if __name__ == "__main__":
    unittest.main()
