"""Golden vectors and negative controls for the test harness itself."""
from __future__ import annotations

import hashlib
from pathlib import Path
import tempfile
import unittest

from h1test.integrity import verify
from h1test.fairness import check_weighted_window
from h1test.oracle import CreditDebt, GateReference, arrival_trace, compare_decisions


class SelfCheck(unittest.TestCase):
    def test_golden_credit_vector(self):
        # 2 credits/second, capacity 2: two at t=0, deny a third, then
        # t=0.5 repays exactly one unit. This is a hand-checkable vector.
        reference = GateReference(CreditDebt(120, 2),
                                  {"a": CreditDebt(600, 10)})
        outcomes = [reference.attempt(t, "a")
                    for t in (0.0, 0.0, 0.0, 0.5, 0.5, 1.0)]
        self.assertEqual(outcomes, [True, True, False, True, False, True])
        self.assertEqual(len(reference.accepted), 4)

    def test_child_denial_never_consumes_parent(self):
        reference = GateReference(CreditDebt(60, 2),
                                  {"a": CreditDebt(60, 1),
                                   "b": CreditDebt(60, 1)})
        self.assertTrue(reference.attempt(0.0, "a"))
        self.assertFalse(reference.attempt(0.0, "a"))
        self.assertEqual(reference.gate.debt, 1.0)
        self.assertTrue(reference.attempt(0.0, "b"))
        self.assertEqual(reference.gate.debt, 2.0)

    def test_seed_is_reproducible_and_changes_trace(self):
        self.assertEqual(arrival_trace(123), arrival_trace(123))
        self.assertNotEqual(arrival_trace(123), arrival_trace(124))
        self.assertEqual(len(arrival_trace(123)), 600)

    def test_mutant_overgrant_is_caught(self):
        # Negative control: a mutant grants every request. The self-check
        # succeeds only if the comparator actually rejects that bad SUT.
        reference = GateReference(CreditDebt(60, 1),
                                  {"a": CreditDebt(600, 10)})
        with self.assertRaisesRegex(AssertionError, "step=1"):
            compare_decisions(reference, lambda _t, _b: True,
                              [(0.0, "a"), (0.0, "a")])

    def test_mutant_undergrant_is_caught(self):
        reference = GateReference(CreditDebt(60, 1),
                                  {"a": CreditDebt(600, 10)})
        with self.assertRaisesRegex(AssertionError, "step=0"):
            compare_decisions(reference, lambda _t, _b: False,
                              [(0.0, "a")])

    def test_integrity_detects_both_tamper_and_missing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "example.txt"
            target.write_bytes(b"known")
            digest = hashlib.sha256(b"known").hexdigest()
            (root / "SHA256SUMS").write_text(f"{digest}  example.txt\n")
            self.assertEqual(verify(root), [])
            target.write_bytes(b"altered")
            self.assertIn("checksum mismatch: example.txt", verify(root))
            target.unlink()
            self.assertIn("missing file: example.txt", verify(root))

    def test_fairness_checker_rejects_equal_share_mutant(self):
        # A 3:1 quantum scheduler grants 6 A and 2 B in eight turns.
        valid = list("AAABAAAB")
        self.assertEqual(check_weighted_window(valid, {"A": 3, "B": 1},
                                                start=0, length=8),
                         {"A": 6, "B": 2})
        # The v2 pseudocode can degenerate to this 1:1 pattern; the
        # negative control proves the checker does not silently accept it.
        with self.assertRaisesRegex(AssertionError, "bucket=A"):
            check_weighted_window(list("ABABABAB"), {"A": 3, "B": 1},
                                  start=0, length=8)


if __name__ == "__main__":
    unittest.main()
