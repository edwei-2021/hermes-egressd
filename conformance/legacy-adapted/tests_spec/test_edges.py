"""Additional G01/G02/G07/G08/G10/G12 boundary and client-wire cases.

These checks use the public UDS interface and a 127.0.0.1 fixture. Time-based
cases use generous deadlines and test *classification*, not scheduler p99.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import json
import socket
import tempfile
import threading
import time
import unittest

from h1test.spec_support import (candidate_policy, wait_until, waiters,
                                 write_policy)
from h1test.support import Daemon


class DisabledEpochG01G08(unittest.TestCase):
    def test_disable_and_reenable_monotonic_epoch_and_state(self):
        with tempfile.TemporaryDirectory(prefix="h1-epoch-toggle-") as directory:
            enabled = candidate_policy(gate_rate=1, gate_burst=2)
            # Preprovision worker and connection capacity: enabling a gate
            # cannot hot-reload a server that started with disabled defaults.
            enabled["server"].update(max_workers=280, max_connections=640)
            disabled = dict(enabled)
            disabled.pop("egress_gate")
            daemon = Daemon(Path(directory), disabled)
            try:
                original = daemon.result("gate_state")
                self.assertFalse(original["enabled"])
                self.assertEqual(original["epoch"], 0)
                self.assertIsNone(original["tokens"])
                write_policy(daemon.policy_file, enabled)
                daemon.acquire("a")  # trigger reload on a public request
                wait_until(lambda: daemon.result("gate_state")["epoch"] == 1,
                           label="first enable")
                self.assertTrue(daemon.result("gate_state")["enabled"])
                write_policy(daemon.policy_file, disabled)
                daemon.acquire("a")
                wait_until(lambda: daemon.result("gate_state")["epoch"] == 2,
                           label="disable")
                off = daemon.result("gate_state")
                self.assertFalse(off["enabled"])
                self.assertIsNone(off["tokens"])
                write_policy(daemon.policy_file, enabled)
                daemon.acquire("a")
                wait_until(lambda: daemon.result("gate_state")["epoch"] == 3,
                           label="reenable")
            finally:
                daemon.close()

    def test_waiting_acquire_is_canceled_when_gate_disabled(self):
        with tempfile.TemporaryDirectory(prefix="h1-gate-disable-") as directory:
            p = candidate_policy()
            daemon = Daemon(Path(directory), p)
            try:
                initial = daemon.acquire("a")["permit"]["permit_id"]
                daemon.complete(initial)
                with ThreadPoolExecutor(max_workers=1) as pool:
                    waiting = pool.submit(daemon.acquire, "b", 5, "disable-me")
                    wait_until(lambda: waiters(daemon) == 1,
                               label="waiter before disable")
                    disabled = dict(p)
                    disabled.pop("egress_gate")
                    write_policy(daemon.policy_file, disabled)
                    daemon.acquire("a")  # mtime trigger
                    result = waiting.result(timeout=3)
                self.assertEqual(result["deny"]["reason"], "gate_disabled")
                self.assertEqual(waiters(daemon), 0)
            finally:
                daemon.close()


class ProbeAndFramingG02G07(unittest.TestCase):
    def test_half_open_probe_does_not_bypass_empty_global_gate(self):
        with tempfile.TemporaryDirectory(prefix="h1-probe-parent-") as directory:
            p = candidate_policy(gate_rate=1, gate_burst=1)
            p["breaker"] = {"window_s": 1, "trip_count": 1,
                            "base_s": 0.1, "max_s": 2, "jitter": 0}
            daemon = Daemon(Path(directory), p)
            try:
                permit = daemon.acquire("a")["permit"]["permit_id"]
                daemon.result("complete", {"permit_id": permit,
                                           "outcome": {"http_status": 429}})
                time.sleep(0.2)  # breaker cooldown, much shorter than gate refill
                self.assertEqual(daemon.acquire("a")["deny"]["reason"],
                                 "global_rate_exhausted")
            finally:
                daemon.close()

    def test_oversize_line_and_idle_line_timeout_have_wire_errors(self):
        with tempfile.TemporaryDirectory(prefix="h1-frame-") as directory:
            p = candidate_policy()
            p["server"]["max_request_bytes"] = 1024
            p["server"]["line_read_timeout_s"] = 0.1
            daemon = Daemon(Path(directory), p)
            try:
                for content in (b" " * 1025 + b"\n", b""):
                    with self.subTest(oversize=bool(content)):
                        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                            client.settimeout(2)
                            client.connect(daemon.sock)
                            if content:
                                client.sendall(content)
                            reply = bytearray()
                            while not reply.endswith(b"\n"):
                                piece = client.recv(4096)
                                self.assertTrue(piece, "expected one error line")
                                reply.extend(piece)
                        response = json.loads(reply)
                        self.assertIsNone(response["id"])
                        self.assertEqual(response["error"]["class"], "DENY_POLICY")
                        self.assertEqual(response["error"]["code"], "bad_request")
            finally:
                daemon.close()

    def test_overload_protocol_error_maps_to_retryable_client_exception(self):
        # A miniature UDS peer isolates the client's `error.class` mapping
        # from server admission, which is tested separately above.
        from egressd_client import EgressClient, EgressRetryAfter

        with tempfile.TemporaryDirectory(prefix="h1-overload-client-") as directory:
            path = str(Path(directory) / "peer.sock")
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(path)
            listener.listen(1)
            def reply_overload():
                with listener:
                    conn, _ = listener.accept()
                    with conn:
                        conn.recv(4096)
                        conn.sendall(json.dumps({
                            "id": 1, "error": {"class": "RETRY_AFTER",
                                               "code": "server_overloaded",
                                               "message": "busy",
                                               "retry_after_s": 0.5}}
                        ).encode() + b"\n")
            thread = threading.Thread(target=reply_overload, daemon=True)
            thread.start()
            client = EgressClient(path, infer_bucket=False)
            try:
                with self.assertRaises(EgressRetryAfter) as caught:
                    client.health()
                self.assertEqual(caught.exception.code, "server_overloaded")
                self.assertEqual(caught.exception.retry_after_s, 0.5)
            finally:
                client.close()
                thread.join(timeout=2)


class RetiredLateAndHttpG10G12(unittest.TestCase):
    def test_retired_permit_can_complete_late_after_lease_expiry(self):
        with tempfile.TemporaryDirectory(prefix="h1-retired-late-") as directory:
            p = candidate_policy(gate_rate=6000, gate_burst=20)
            p["lease_s"] = 0.5
            daemon = Daemon(Path(directory), p)
            try:
                old = daemon.acquire("a")["permit"]["permit_id"]
                removed = candidate_policy(gate_rate=6000, gate_burst=20,
                                           names=("b",))
                removed["lease_s"] = 0.5
                write_policy(daemon.policy_file, removed)
                daemon.acquire("b")
                wait_until(lambda: daemon.result("gate_state")["epoch"] == 2,
                           label="retired bucket")
                time.sleep(1.3)  # current L0 reaper ticks at one second
                late = daemon.complete(old)
                self.assertTrue(late["ok"])
                self.assertTrue(late["late"])
                duplicate = daemon.complete(old)
                self.assertTrue(duplicate["duplicate"])
            finally:
                daemon.close()

    def test_denied_client_never_contacts_local_http_fixture(self):
        from egressd_client import EgressClient, EgressRetryAfter

        class LocalFixture(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass
            def do_GET(self):
                self.server.hits += 1
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"OK")

        with tempfile.TemporaryDirectory(prefix="h1-local-http-") as directory:
            fixture = ThreadingHTTPServer(("127.0.0.1", 0), LocalFixture)
            fixture.hits = 0
            thread = threading.Thread(target=fixture.serve_forever, daemon=True)
            thread.start()
            daemon = None
            client = None
            try:
                daemon = Daemon(Path(directory), candidate_policy())
                client = EgressClient(daemon.sock, infer_bucket=False)
                url = f"http://127.0.0.1:{fixture.server_port}/fixture"
                self.assertEqual(client.get(url, bucket="a").status_code, 200)
                with self.assertRaises(EgressRetryAfter) as denied:
                    client.get(url, bucket="a")
                self.assertEqual(denied.exception.code, "global_rate_exhausted")
                self.assertEqual(fixture.hits, 1)
            finally:
                if client:
                    client.close()
                if daemon:
                    daemon.close()
                fixture.shutdown()
                fixture.server_close()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
