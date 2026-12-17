"""Pinned H1-05 regressions: deterministic, offline, no network sockets.

Run with: python3 -m unittest discover -s tests -p test_review_regressions.py -v
The separate vendored conformance suite covers real Unix socket behavior.
"""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from egressd.core import Governor
from egressd.statestore import EV_GEP, StateError, StateStore


class Audit:
    def __init__(self):
        self.events = []

    def emit(self, name, **fields):
        self.events.append((name, fields))


def policy(gated=True, rate=600000, burst=128, names=("a", "b")):
    p = {"version": 1, "lease_s": 120, "domains": {},
         "buckets": {n: {"rate_per_min": 60000, "burst": 100,
                         "concurrency": 100, "daily": 1000}
                     for n in names},
         "server": {"max_workers": 104, "max_connections": 128}}
    if gated:
        p["egress_gate"] = {"rate_per_min": rate, "burst": burst,
                            "max_waiters_total": 80,
                            "max_waiters_per_bucket": 80}
    return p


class ReviewRegressions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="hermes-review-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "policy.json"
        self.audit = Audit()

    def write(self, value):
        tmp = self.path.with_suffix(".new")
        tmp.write_text(json.dumps(value), encoding="utf-8")
        os.replace(tmp, self.path)

    def governor(self, value=None, state="state", **kwargs):
        if value is not None:
            self.write(value)
        store = (StateStore(str(self.root / state), self.audit)
                 if "egress_gate" in json.loads(self.path.read_text()) else None)
        g = Governor(str(self.path), self.audit, store=store, **kwargs)
        self.addCleanup(self.stop, g)
        return g

    @staticmethod
    def stop(g):
        g._reaper_stop.set()
        g._reaper.join(timeout=2)
        g.store.close()

    def test_journal_w_is_wall_time(self):
        g = self.governor(policy())
        first = json.loads((self.root / "state/journal.jsonl")
                           .read_text().splitlines()[0])
        self.assertLess(abs(first["w"] - time.time()), 2)
        self.assertNotEqual(first["w"], round(time.monotonic(), 3))

    def test_complete_gep_replay_does_not_invent_credit(self):
        old = policy(rate=1, burst=2)
        self.write(old)
        store = StateStore(str(self.root / "state"), self.audit)
        g = Governor(str(self.path), self.audit, store=store)
        for name in ("a", "b"):
            pid = g.acquire(name, "get")["permit"]["permit_id"]
            g.complete(pid, {"http_status": 200})
        g._reaper_stop.set()
        g._reaper.join(timeout=2)
        store.close()  # simulate SIGKILL: no final snapshot

        self.write(policy(rate=2, burst=1))
        second = StateStore(str(self.root / "state"), self.audit)
        original = second.append

        def kill_after_full_gep(kind, **fields):
            result = original(kind, **fields)
            if kind == EV_GEP and fields["epoch"] == 2:
                raise OSError("injected after full GEP")
            return result

        second.append = kill_after_full_gep
        with self.assertRaises(StateError):
            Governor(str(self.path), self.audit, store=second)
        second.close()

        restored = self.governor(state="state")
        self.assertEqual(restored.gate.epoch, 2)
        self.assertLess(restored.gate.tokens, 1)
        self.assertEqual(restored.acquire("a", "get", 0)["deny"]["reason"],
                         "global_rate_exhausted")

    def test_missing_gep_with_intent_fails_closed(self):
        g = self.governor(policy(rate=1, burst=2))
        # Release this instance's single-writer lock before the next boot.
        self.stop(g)
        self.write(policy(rate=2, burst=1))
        store = StateStore(str(self.root / "state"), self.audit)

        def fail_before(kind, **fields):
            if kind == EV_GEP and fields["epoch"] == 2:
                raise OSError("injected before GEP")
            return StateStore.append(store, kind, **fields)

        store.append = fail_before
        with self.assertRaises(StateError) as failure:
            Governor(str(self.path), self.audit, store=store)
        self.assertEqual(failure.exception.code, "io")
        store.close()
        next_store = StateStore(str(self.root / "state"), self.audit)
        try:
            with self.assertRaises(StateError) as corrupt:
                Governor(str(self.path), self.audit, store=next_store)
            self.assertEqual(corrupt.exception.code, "corrupt")
        finally:
            next_store.close()

    def test_legacy_monotonic_journal_does_not_refill_on_boot(self):
        self.write(policy(rate=1, burst=2))
        store = StateStore(str(self.root / "state"), self.audit)
        g = Governor(str(self.path), self.audit, store=store)
        for name in ("a", "b"):
            pid = g.acquire(name, "get")["permit"]["permit_id"]
            g.complete(pid, {"http_status": 200})
        self.stop(g)
        journal = self.root / "state/journal.jsonl"
        records = [json.loads(s) for s in journal.read_text().splitlines()]
        for index, rec in enumerate(records):
            rec["w"] = 1000.0 + index / 1000  # pinned buggy revision
        journal.write_text("\n".join(json.dumps(r) for r in records) + "\n")
        self.write(policy(rate=2, burst=1))
        restored = self.governor(state="state")
        self.assertEqual(restored.gate.epoch, 2)
        self.assertLess(restored.gate.tokens, 1)
        self.assertEqual(restored.acquire("a", "get", 0)["deny"]["reason"],
                         "global_rate_exhausted")


    def test_disable_cancels_waiters(self):
        p = policy()
        g = self.governor(p)
        with g.cond:
            waiter = g._enqueue(g.state["a"], "get", "waiting", g._now() + 60)
        p.pop("egress_gate")
        self.write(p)
        g.reload_if_changed(force_audit=True)
        self.assertEqual(waiter.result["deny"]["reason"], "gate_disabled")
        self.assertEqual(waiter.result["deny"]["retry_after_s"], 0.5)
        self.assertEqual(g.waiters_total, 0)

    def test_failed_snapshot_never_returns_success(self):
        g = self.governor(policy())

        def fail(_gov):
            raise OSError("injected final snapshot failure")

        g.store.final_snapshot = fail
        with self.assertRaises(StateError):
            g.shutdown()


if __name__ == "__main__":
    unittest.main()
