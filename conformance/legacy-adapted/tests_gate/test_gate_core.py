"""H1-05 admission conformance through the existing Governor API.

These tests are intentionally red against the reviewed v2 *spec-only* commit.
They should turn green when the global gate is implemented. All assertions
check public decisions, not private scheduler data structures.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest

import yaml

from h1test.oracle import CreditDebt, GateReference, arrival_trace, compare_decisions
from h1test.support import DirectGovernor, policy

REPO = os.environ["HERMES_REPO"]
sys.path.insert(0, REPO)
from egressd.policy import PolicyError, load  # noqa: E402

SEED = int(os.environ.get("HERMES_TEST_SEED", "20261216"))


class PolicyContract(unittest.TestCase):
    def load_policy(self, config):
        with tempfile.TemporaryDirectory(prefix="h1-policy-") as directory:
            path = Path(directory) / "policy.yaml"
            path.write_text(yaml.safe_dump(config), encoding="utf-8")
            return load(str(path))[0]

    def test_explicit_gate_and_null_disable_are_valid(self):
        # A disabled block is allowed by v2; an enabled block must survive
        # load() so subsequent tests actually exercise the parent gate.
        self.assertIn("egress_gate", self.load_policy(policy()))
        config = policy()
        config["egress_gate"] = None
        self.assertIsNone(self.load_policy(config)["egress_gate"])

    def test_bad_gate_parameters_are_rejected_at_policy_boundary(self):
        # Unknown keys, boolean numerics and nonpositive weights must fail
        # at startup, before the daemon could issue an ungoverned permit.
        variants = [
            (lambda p: p["egress_gate"].update(rate_per_min=True), "rate_per_min"),
            (lambda p: p["egress_gate"].update(burst=0), "burst"),
            (lambda p: p["egress_gate"].update(unknown=1), "unknown"),
            (lambda p: p["buckets"]["a"].update(gate_weight=0), "gate_weight"),
        ]
        for mutate, field in variants:
            with self.subTest(field=field):
                config = policy()
                mutate(config)
                # Reject for the relevant field. A legacy parser that only
                # says "unknown egress_gate" must not produce false green.
                with self.assertRaisesRegex(PolicyError, field):
                    self.load_policy(config)


class AdmissionContract(unittest.TestCase):
    def test_parent_burst_is_shared_across_children(self):
        with DirectGovernor(policy(gate_rate=120, gate_burst=5)) as h:
            # Five immediate grants, even when divided across two buckets.
            for bucket in ("a", "b", "a", "b", "a"):
                result = h.request(bucket)
                self.assertIn("permit", result)
            denied = h.request("b")
            self.assertEqual(denied["deny"]["reason"],
                             "global_rate_exhausted")
            self.assertGreater(denied["deny"]["retry_after_s"], 0)
            # Refilling exactly one parent credit must permit exactly one
            # more request, regardless of which child tries first.
            h.clock.advance(0.5)
            self.assertIn("permit", h.request("b"))
            self.assertEqual(h.request("a")["deny"]["reason"],
                             "global_rate_exhausted")

    def test_local_daily_denial_does_not_debit_parent(self):
        config = policy(gate_rate=1, gate_burst=2)
        config["buckets"]["a"]["daily"] = 1
        with DirectGovernor(config) as h:
            self.assertIn("permit", h.request("a"))
            self.assertEqual(h.request("a")["deny"]["reason"], "daily_budget")
            self.assertIn("permit", h.request("b"))
            self.assertEqual(h.request("b")["deny"]["reason"],
                             "global_rate_exhausted")

    def test_seeded_parent_and_child_decisions_match_independent_debt(self):
        config = policy(gate_rate=24, gate_burst=4)
        config["buckets"]["a"].update(rate_per_min=18, burst=2)
        config["buckets"]["b"].update(rate_per_min=30, burst=3)
        with DirectGovernor(config) as h:
            reference = GateReference(
                CreditDebt(24, 4, last_s=h.clock.now),
                {"a": CreditDebt(18, 2, last_s=h.clock.now),
                 "b": CreditDebt(30, 3, last_s=h.clock.now)})
            trace = [(h.clock.now + t, bucket)
                     for t, bucket in arrival_trace(SEED, 600)]

            def actual(now_s, bucket):
                h.clock.advance(now_s - h.clock.now)
                return "permit" in h.request(bucket)

            try:
                compare_decisions(reference, actual, trace)
            except AssertionError as exc:
                self.fail(f"seed={SEED} {exc}")
            self.assertGreater(len(reference.accepted), 0)
            self.assertLess(len(reference.accepted), len(trace))

    def test_hot_reload_refills_at_old_rate_then_uses_new_rate(self):
        # At t=0 a burst=1 gate is empty. The first 0.25 s at 2/s yields
        # 0.5 credit. After reload to 1/s, another 0.25 s yields 0.25,
        # so a request must still be denied; the next 0.25 s completes 1.
        config = policy(gate_rate=120, gate_burst=1)
        with DirectGovernor(config) as h:
            self.assertIn("permit", h.request("a"))
            h.clock.advance(0.25)
            config["egress_gate"]["rate_per_min"] = 60
            h.path.write_text(yaml.safe_dump(config), encoding="utf-8")
            h.gov.reload_if_changed()
            h.clock.advance(0.25)
            self.assertEqual(h.request("b")["deny"]["reason"],
                             "global_rate_exhausted")
            h.clock.advance(0.25)
            self.assertIn("permit", h.request("b"))

    def test_half_open_probe_is_counted_by_parent_gate(self):
        # A 429 opens the child breaker after consuming the gate's only
        # token. At the next half-open time, the probe must wait for the
        # *global* budget. Its child token bypass is preserved.
        config = policy(gate_rate=1, gate_burst=1)
        config["breaker"]["trip_count"] = 1
        config["breaker"]["base_s"] = 1
        with DirectGovernor(config) as h:
            first = h.gov.acquire("a", "trip", timeout_s=0)["permit"]["permit_id"]
            h.gov.complete(first, {"http_status": 429})
            h.clock.advance(2.0)
            denied = h.gov.acquire("a", "probe", timeout_s=0)
            # 預期改寫（ adapted 版，依明確修訂之書面契約）：SPEC v0.4
            # §6.7.3 —— 探測證無水 → global_rate_exhausted（不佔探測
            # 名額）。v0.3 舊包歸因 breaker_open 已被取代；「不觸發
            # 半開」之下一斷言不變，oracle 未弱化。
            self.assertEqual(denied["deny"]["reason"],
                             "global_rate_exhausted")
            self.assertFalse(any(event == "breaker_half_open"
                                 for event, _fields in h.audit.records))
            h.clock.advance(58.0)
            probe = h.gov.acquire("a", "probe", timeout_s=0)
            self.assertTrue(probe["permit"]["probe"])
            h.gov.complete(probe["permit"]["permit_id"], {"http_status": 200})


if __name__ == "__main__":
    unittest.main()
