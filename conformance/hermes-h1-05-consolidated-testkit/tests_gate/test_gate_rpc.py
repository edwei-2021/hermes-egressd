"""Real Unix-socket and local HTTP integration tests for H1-05.

Run on Linux/WSL2 with AF_UNIX support. Every daemon has a private policy,
audit log and state directory. The only HTTP server binds to 127.0.0.1;
these tests never contact an external website.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest

from h1test.support import Daemon, policy
from h1test.fairness import check_weighted_window

SEED = int(os.environ.get("HERMES_TEST_SEED", "20261216"))


class LocalHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        with self.server.counter_lock:
            self.server.hits += 1
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")


class GateRpcContract(unittest.TestCase):
    def test_client_global_denial_is_retryable_and_never_hits_site(self):
        from egressd_client import EgressClient, EgressRetryAfter

        # The client must map the new result.deny reason; JSON-RPC itself
        # returns a normal result, so testing only the raw RPC is insufficient.
        with tempfile.TemporaryDirectory(prefix="h1-client-") as directory:
            server = ThreadingHTTPServer(("127.0.0.1", 0), LocalHandler)
            server.hits = 0
            server.counter_lock = threading.Lock()
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            daemon = None
            client = None
            try:
                daemon = Daemon(Path(directory), policy(gate_rate=1, gate_burst=1))
                client = EgressClient(daemon.sock, infer_bucket=False)
                url = f"http://127.0.0.1:{server.server_port}/ok"
                self.assertEqual(client.get(url, bucket="a").status_code, 200)
                with self.assertRaises(EgressRetryAfter) as caught:
                    client.get(url, bucket="a")
                self.assertEqual(caught.exception.code, "global_rate_exhausted")
                self.assertGreater(caught.exception.retry_after_s, 0)
                with server.counter_lock:
                    self.assertEqual(server.hits, 1)
                denies = [x for x in daemon.audit()
                          if x["event"] == "acquire_deny"
                          and x.get("reason") == "global_rate_exhausted"]
                self.assertEqual(len(denies), 1)
            finally:
                if client:
                    client.close()
                if daemon:
                    daemon.close()
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_same_bucket_fifo_with_real_waiters(self):
        # First permit drains the global burst. W1 registers before W2;
        # their response/audit order must follow the per-bucket FIFO rule.
        with tempfile.TemporaryDirectory(prefix="h1-fifo-") as directory:
            d = Daemon(Path(directory), policy(gate_rate=120, gate_burst=1))
            try:
                initial = d.acquire("a")["permit"]["permit_id"]
                d.complete(initial)
                with ThreadPoolExecutor(max_workers=2) as pool:
                    w1 = pool.submit(d.acquire, "a", 3.0, "W1")
                    time.sleep(0.12)
                    self.assertFalse(w1.done())
                    w2 = pool.submit(d.acquire, "a", 3.0, "W2")
                    r1, r2 = w1.result(timeout=5), w2.result(timeout=5)
                self.assertIn("permit", r1)
                self.assertIn("permit", r2)
                grants = [x.get("trace_id") for x in d.audit()
                          if x["event"] == "acquire_ok"
                          and x.get("trace_id") in {"W1", "W2"}]
                self.assertEqual(grants, ["W1", "W2"])
                d.complete(r1["permit"]["permit_id"])
                d.complete(r2["permit"]["permit_id"])
            finally:
                d.close()

    def test_waiter_wakes_when_credit_arrives_before_reaper_tick(self):
        # Gate refill is due at ~0.5 s. An 0.85 s deadline precedes the
        # existing 1 s reaper fallback; a timer-only-on-reaper design fails.
        with tempfile.TemporaryDirectory(prefix="h1-timer-") as directory:
            d = Daemon(Path(directory), policy(gate_rate=120, gate_burst=1))
            try:
                first = d.acquire("a")["permit"]["permit_id"]
                d.complete(first)
                start = time.monotonic()
                result = d.acquire("b", timeout_s=0.85)
                elapsed = time.monotonic() - start
                self.assertIn("permit", result)
                self.assertGreaterEqual(elapsed, 0.35)
                self.assertLess(elapsed, 0.85)
                d.complete(result["permit"]["permit_id"])
            finally:
                d.close()

    def test_zero_timeout_arrivals_cannot_bypass_existing_waiter(self):
        # Repeated immediate callers can otherwise steal each replenished
        # token just before the scheduler tick. Assert audit grant order,
        # not thread return order (which can vary by OS scheduling).
        with tempfile.TemporaryDirectory(prefix="h1-bypass-") as directory:
            d = Daemon(Path(directory), policy(gate_rate=120, gate_burst=1))
            try:
                first = d.acquire("a")["permit"]["permit_id"]
                d.complete(first)
                with ThreadPoolExecutor(max_workers=1) as pool:
                    waiter = pool.submit(d.acquire, "b", 1.5, "old-B")
                    time.sleep(0.12)
                    self.assertFalse(waiter.done())
                    until = time.monotonic() + 1.1
                    while not waiter.done() and time.monotonic() < until:
                        attempt = d.acquire("a", timeout_s=0,
                                            trace_id="fresh-A")
                        if "permit" in attempt:
                            d.complete(attempt["permit"]["permit_id"])
                        time.sleep(0.01)
                    result = waiter.result(timeout=2)
                self.assertIn("permit", result)
                grants = [x.get("bucket") for x in d.audit()
                          if x["event"] == "acquire_ok"]
                self.assertEqual(grants[:2], ["a", "b"],
                                 f"seed={SEED} first grants={grants[:8]}")
                d.complete(result["permit"]["permit_id"])
            finally:
                d.close()

    def test_weighted_turns_under_continuous_backlog(self):
        # One initial token may go directly to either bucket. A 250 ms
        # refill gap gives the other 15 handlers time to register before
        # scheduled turns. The next eight grants must favor weight 3:1.
        with tempfile.TemporaryDirectory(prefix="h1-weight-") as directory:
            d = Daemon(Path(directory),
                       policy(gate_rate=240, gate_burst=1, weights=(3, 1)))
            try:
                barrier = threading.Barrier(16)

                def attempt(index):
                    barrier.wait(timeout=6)
                    bucket = "a" if index < 8 else "b"
                    result = d.acquire(bucket, timeout_s=12,
                                       trace_id=f"seed-{SEED}-{index}")
                    if "permit" in result:
                        d.complete(result["permit"]["permit_id"])
                    return result

                with ThreadPoolExecutor(max_workers=16) as pool:
                    results = list(pool.map(attempt, range(16)))
                self.assertTrue(all("permit" in x for x in results), results)
                sequence = [x["bucket"] for x in d.audit()
                            if x["event"] == "acquire_ok"]
                self.assertEqual(len(sequence), 16)
                counts = check_weighted_window(sequence, {"a": 3, "b": 1},
                                               start=1, length=8,
                                               tolerance=1)
                self.assertGreaterEqual(counts["a"], 5,
                                        f"seed={SEED} grants={sequence[:12]}")
            finally:
                d.close()

    def test_gate_debit_survives_sigkill_before_snapshot(self):
        # This catches replay implementations that reconstruct gate waterline
        # using only the current policy or forget it entirely after a crash.
        with tempfile.TemporaryDirectory(prefix="h1-replay-") as directory:
            root = Path(directory)
            p = policy(gate_rate=1, gate_burst=2)
            first = Daemon(root, p)
            try:
                for bucket in ("a", "b"):
                    granted = first.acquire(bucket)["permit"]["permit_id"]
                    first.complete(granted)
                self.assertEqual(first.acquire("a")["deny"]["reason"],
                                 "global_rate_exhausted")
                first.kill9()
            finally:
                first.close()
            second = Daemon(root, p, rewrite=False)
            try:
                self.assertEqual(second.acquire("b")["deny"]["reason"],
                                 "global_rate_exhausted")
            finally:
                second.close()


if __name__ == "__main__":
    unittest.main()
