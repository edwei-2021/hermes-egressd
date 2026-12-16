"""G08–G11 crash, reload, retired-permit, shutdown and client-uncertainty tests.

Fault cases run a *subprocess* with kit-owned sitecustomize; no repository file
is edited. Exit and replay assertions use the persisted state directory, not
an in-memory mock. Only temporary Unix sockets and localhost URLs are used.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from h1test.spec_support import (candidate_policy, wait_until, waiters,
                                 write_policy)
from h1test.support import Daemon

KIT = Path(__file__).resolve().parents[1]


def start_replay_process(root: Path, stage: str | None = None) -> tuple[int, str]:
    """Start once and require an early exit for the injected failure cases.

    If the daemon unexpectedly serves, terminate it before reporting failure;
    this prevents a test from leaving a live process holding the state lock.
    """

    repo = os.environ["HERMES_REPO"]
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    env["PYTHONPATH"] = os.pathsep.join((str(KIT / "fault_hook"), repo,
                                          env.get("PYTHONPATH", "")))
    if stage:
        env["HERMES_FAULT_GEP_STAGE"] = stage
        env["HERMES_FAULT_EPOCH"] = "2"
    proc = subprocess.Popen(
        [sys.executable, "-m", "egressd", "--socket", str(root / "egressd.sock"),
         "--policy", str(root / "policy.yaml"), "--audit", str(root / "audit.jsonl"),
         "--state-dir", str(root / "state")],
        cwd=repo, env=env, stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE, text=True)
    try:
        code = proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=3)
        raise AssertionError(f"fault={stage!r}: daemon served instead of failing")
    detail = proc.stderr.read()
    proc.stderr.close()
    return code, detail


class EpochAndFaultsG08G09(unittest.TestCase):
    def _spent_old_epoch(self, root: Path) -> dict:
        old = candidate_policy(gate_rate=1, gate_burst=2)
        daemon = Daemon(root, old)
        try:
            for name in ("a", "b"):
                permit = daemon.acquire(name)["permit"]["permit_id"]
                daemon.complete(permit)
            self.assertEqual(daemon.result("gate_state")["epoch"], 1)
            daemon.kill9()  # no graceful snapshot: journal replay is required
        finally:
            daemon.close()
        changed = candidate_policy(gate_rate=2, gate_burst=1)
        write_policy(root / "policy.yaml", changed)
        return changed

    def test_complete_gep_replays_after_kill_before_live_apply(self):
        with tempfile.TemporaryDirectory(prefix="h1-g08-") as directory:
            root = Path(directory)
            changed = self._spent_old_epoch(root)
            code, detail = start_replay_process(root, "kill_after")
            self.assertEqual(code, 77, detail)
            # Matching transition intent plus complete fsynced GEP must be
            # applied exactly once even though live state was never changed.
            daemon = Daemon(root, changed, rewrite=False)
            try:
                self.assertEqual(daemon.result("gate_state")["epoch"], 2)
                self.assertEqual(daemon.acquire("a")["deny"]["reason"],
                                 "global_rate_exhausted")
            finally:
                daemon.close()

    def test_torn_or_missing_gep_fails_closed_on_replay(self):
        for stage in ("before", "mid"):
            with self.subTest(stage=stage):
                with tempfile.TemporaryDirectory(prefix="h1-g09-") as directory:
                    root = Path(directory)
                    self._spent_old_epoch(root)
                    code, detail = start_replay_process(root, stage)
                    self.assertEqual(code, 3, detail)
                    # A second unmodified boot must not treat the pending
                    # transition intent as an ordinary dropped JSONL tail.
                    again, detail = start_replay_process(root)
                    self.assertEqual(again, 3, detail)

    def test_complete_gep_then_reported_io_failure_can_recover(self):
        with tempfile.TemporaryDirectory(prefix="h1-g09-after-") as directory:
            root = Path(directory)
            changed = self._spent_old_epoch(root)
            code, detail = start_replay_process(root, "after")
            self.assertEqual(code, 3, detail)
            daemon = Daemon(root, changed, rewrite=False)
            try:
                self.assertEqual(daemon.result("gate_state")["epoch"], 2)
            finally:
                daemon.close()

    def test_l0_1_snapshot_with_live_permit_migrates_without_loss(self):
        # Faithful old StateStore._serialize keys, built at test time so its
        # lease remains live regardless of when the archive is executed.
        # The new daemon must migrate the old format before replacing it.
        with tempfile.TemporaryDirectory(prefix="h1-old-snapshot-") as directory:
            root = Path(directory)
            state_dir = root / "state"
            state_dir.mkdir()
            p = candidate_policy(gate_rate=6000, gate_burst=20)
            p.pop("egress_gate")
            now = time.time()
            buckets = {}
            for name in ("a", "b"):
                buckets[name] = {
                    "tokens": 5.0, "refill_w": now,
                    "date": time.strftime("%Y-%m-%d"), "daily_used": 0,
                    "level": 0, "until_w": None, "opened_at_w": None,
                    "probe_out": False, "active_probe": None,
                    "give_up": False, "violations": 0,
                    "counters": {"acquired": 0, "denied": 0,
                                 "completed": 0, "throttle": 0, "errors": 0},
                    "throttles_w": [], "permits": {}, "closed": []}
            buckets["a"]["permits"]["legacy-permit-001"] = {
                "probe": False, "exp_w": now + 60,
                "trace_id": "migration", "op": "get"}
            buckets["a"]["daily_used"] = 1
            buckets["a"]["counters"]["acquired"] = 1
            (state_dir / "state.json").write_text(json.dumps({
                "state_version": "l0.1", "ts_w": now,
                "seq_applied": 0, "buckets": buckets}), encoding="utf-8")
            (state_dir / "journal.jsonl").write_text("", encoding="utf-8")
            daemon = Daemon(root, p)
            try:
                self.assertTrue(daemon.complete("legacy-permit-001")["ok"])
                self.assertEqual(daemon.result("gate_state")["epoch"], 0)
            finally:
                daemon.close()
            migrated = json.loads((state_dir / "state.json").read_text())
            self.assertEqual(migrated["state_version"], "l0.2")


class RetirementAndShutdownG10G11(unittest.TestCase):
    def test_old_permit_survives_remove_restart_and_same_name_readd(self):
        with tempfile.TemporaryDirectory(prefix="h1-g10-") as directory:
            root = Path(directory)
            initial = candidate_policy(gate_rate=6000, gate_burst=20)
            first = Daemon(root, initial)
            try:
                old_id = first.acquire("a")["permit"]["permit_id"]
                removed = candidate_policy(gate_rate=6000, gate_burst=20,
                                           names=("b",))
                write_policy(first.policy_file, removed)
                first.acquire("b")  # public operation triggers mtime reload
                wait_until(lambda: first.result("gate_state")["epoch"] == 2,
                           label="bucket A retirement")
                self.assertEqual(first.rpc("acquire", {"bucket": "a"})
                                 ["error"]["code"], "unknown_bucket")
                first.kill9()
            finally:
                first.close()
            second = Daemon(root, removed, rewrite=False)
            try:
                readded = candidate_policy(gate_rate=6000, gate_burst=20)
                write_policy(second.policy_file, readded)
                second.acquire("b")
                wait_until(lambda: second.result("gate_state")["epoch"] == 3,
                           label="new A generation")
                self.assertTrue(second.complete(old_id)["ok"])
                new_id = second.acquire("a")["permit"]["permit_id"]
                self.assertNotEqual(old_id, new_id)
                second.complete(new_id)
            finally:
                second.close()

    def test_waiters_receive_shutdown_reason_once(self):
        with tempfile.TemporaryDirectory(prefix="h1-g11-") as directory:
            daemon = Daemon(Path(directory), candidate_policy())
            try:
                initial = daemon.acquire("a")["permit"]["permit_id"]
                daemon.complete(initial)
                with ThreadPoolExecutor(max_workers=2) as pool:
                    jobs = [pool.submit(daemon.acquire, name, 10, f"shutdown-{name}")
                            for name in ("a", "b")]
                    wait_until(lambda: waiters(daemon) == 2,
                               label="shutdown waiters")
                    daemon.result("shutdown", admin=True)
                    results = [job.result(timeout=4) for job in jobs]
                self.assertEqual([x["deny"]["reason"] for x in results],
                                 ["daemon_shutdown", "daemon_shutdown"])
                self.assertEqual(daemon.proc.wait(timeout=4), 0)
            finally:
                daemon.close()

    def test_failed_final_snapshot_cannot_report_success_exit(self):
        # The subprocess hook turns only final_snapshot into EIO. It leaves
        # startup and ordinary permit decisions unchanged; exit must be
        # nonzero after a failed durability step.
        with tempfile.TemporaryDirectory(prefix="h1-shutdown-io-") as directory:
            repo = os.environ["HERMES_REPO"]
            path = os.pathsep.join((str(KIT / "fault_hook"), repo,
                                    os.environ.get("PYTHONPATH", "")))
            daemon = Daemon(Path(directory), candidate_policy(), extra_env={
                "PYTHONPATH": path, "HERMES_FAULT_SNAPSHOT": "1"})
            try:
                try:
                    daemon.result("shutdown", admin=True)
                except (AssertionError, OSError):
                    pass  # the reply itself can be lost on a failed drain
                self.assertNotEqual(daemon.proc.wait(timeout=4), 0)
            finally:
                daemon.close()

    def test_lost_acquire_reply_is_reported_as_unknown_and_no_http_is_sent(self):
        # A fake UDS peer consumes a valid acquire frame and closes before
        # replying. The client cannot know whether a real daemon committed it.
        from egressd_client import EgressAcquireUncertain, EgressClient

        class NoNetworkSession:
            calls = 0
            def request(self, *_args, **_kwargs):
                self.calls += 1
                raise AssertionError("HTTP request without observed permit")
            def close(self):
                pass

        with tempfile.TemporaryDirectory(prefix="h1-uncertain-") as directory:
            path = str(Path(directory) / "peer.sock")
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(path)
            listener.listen(1)
            def close_after_request():
                with listener:
                    connection, _ = listener.accept()
                    with connection:
                        frame = bytearray()
                        while b"\n" not in frame:
                            chunk = connection.recv(4096)
                            if not chunk:
                                return
                            frame.extend(chunk)
            thread = threading.Thread(target=close_after_request, daemon=True)
            thread.start()
            session = NoNetworkSession()
            client = EgressClient(path, infer_bucket=False, session=session,
                                  rpc_timeout_s=2)
            try:
                with self.assertRaises(EgressAcquireUncertain):
                    client.get("http://127.0.0.1/unused", bucket="a")
                self.assertEqual(session.calls, 0)
            finally:
                client.close()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
