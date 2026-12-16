"""Golden vectors and deliberate mutants for the *test kit itself*.

These tests need no Hermes checkout or third-party packages. A passing
self-check proves that several intentionally wrong observations are rejected;
it does not imply that H1-05 is implemented or accepted in the target repo.
"""
from __future__ import annotations

from fractions import Fraction
import unittest

from h1test.spec_model import (AdmissionOracle, SpentCredit,
                               UnitVisitScheduler, assert_envelope,
                               random_arrivals)


class SpecModelSelfCheck(unittest.TestCase):
    def test_exact_credit_boundary_and_child_denial(self):
        # A has spent its one child credit; parent still has one. Denying A
        # cannot consume the parent's remaining credit, which B may take.
        model = AdmissionOracle(SpentCredit(60, 2),
                                {"a": SpentCredit(1, 1),
                                 "b": SpentCredit(1, 1)})
        self.assertTrue(model.try_once(0, "a"))
        self.assertFalse(model.try_once(0, "a"))
        self.assertTrue(model.try_once(0, "b"))
        self.assertEqual(model.parent.debt, Fraction(2))
        model.parent.advance(1000)
        self.assertEqual(model.parent.debt, Fraction(1))

    def test_weighted_visit_vector_and_redundant_wake(self):
        model = UnitVisitScheduler({"a": 3, "b": 1})
        for index in range(8):
            model.enqueue("a", f"A{index}")
            model.enqueue("b", f"B{index}")
        order = []
        for _ in range(8):
            model.notify()
            model.notify()  # these must not add credit to the active visit
            order.append(model.serve_one()[0])
        self.assertEqual("".join(order), "aaabaaab")

        # A cursor-only 1:1 implementation is a deliberate fairness mutant.
        with self.assertRaises(AssertionError):
            self.assertEqual("abababab", "".join(order))

    def test_ineligible_visit_drops_unused_quantum(self):
        model = UnitVisitScheduler({"a": 3, "b": 1})
        for index in range(8):
            model.enqueue("a", f"A{index}")
            model.enqueue("b", f"B{index}")
        self.assertEqual(model.serve_one()[0], "a")
        self.assertEqual(model.left, 2)
        model.serve_one({"a": False, "b": True})
        self.assertEqual(model.left, 0)
        for _ in range(100):
            model.notify()
        self.assertEqual(model.left, 0)

    def test_window_oracle_rejects_an_extra_permit(self):
        assert_envelope([0, 0, 1000], burst=2, rate_per_min=60)
        with self.assertRaisesRegex(AssertionError, "overgrant"):
            assert_envelope([0, 0, 0], burst=2, rate_per_min=60)

    def test_seed_replay_and_divergence(self):
        a = list(random_arrivals(0x1A05, 40, ("a", "b", "c")))
        self.assertEqual(a, list(random_arrivals(0x1A05, 40, ("a", "b", "c"))))
        self.assertNotEqual(a, list(random_arrivals(0xD2A7, 40, ("a", "b", "c"))))
        self.assertEqual([x[0] for x in a], list(range(40)))


if __name__ == "__main__":
    unittest.main()
