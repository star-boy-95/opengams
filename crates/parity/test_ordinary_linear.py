"""Keep the ordinary models fixed and free of verdicts lost to rounding."""

import unittest
from collections import Counter

import ordinary_linear


class OrdinaryLinearModels(unittest.TestCase):
    def test_programs_are_reproducible_and_cover_every_shape(self):
        items = list(ordinary_linear.cases())
        self.assertEqual(items, list(ordinary_linear.cases()))
        counts = Counter(name.split(".")[0] for name, _ in items)
        self.assertEqual(set(counts), set(ordinary_linear.SHAPES))
        self.assertGreaterEqual(min(counts.values()), 25)

    def test_restated_programs_differ_only_in_their_conditions(self):
        for name, source in list(ordinary_linear.cases())[:40]:
            again = ordinary_linear.restated(name)
            self.assertNotEqual(source, again)
            self.assertEqual(source.splitlines()[-1], again.splitlines()[-1])
        shares = [n for n, _ in ordinary_linear.cases() if n.startswith("shares")]
        for name in shares[:5]:
            self.assertIn("flag1(i) = 1$(", ordinary_linear.restated(name))
        confirmed = ordinary_linear.confirmed
        self.assertTrue(confirmed([(1, 2.0)], [(1, 2.0)]))
        self.assertFalse(confirmed([(7, 2.0)], [(1, 2.0)]))
        self.assertFalse(confirmed([(1, 3.0)], [(1, 2.0)]))
        self.assertFalse(confirmed("an error", "an error"))

    def test_a_withheld_or_changed_verdict_is_a_loss(self):
        lost = ordinary_linear.lost
        self.assertIsNone(lost([(1, 2.0)], [(1, 2.0 + 1e-9)]))
        self.assertIsNone(lost([(7, 2.0)], [(1, 2.0)]))
        self.assertIsNone(lost([(8, 2.0)], [(1, 2.0)]))
        self.assertIsNone(lost([(1, "EPS")], [(1, 0.0)]))
        for expected, found in (
            ([(1, 2.0)], [(7, 2.0)]),
            ([(1, 2.0)], [(8, 2.0)]),
            ([(7, 2.0)], [(7, 2.0)]),
            ([(1, 2.0)], [(1, 3.0)]),
            ([(3, None)], [(4, None)]),
            ([(1, 2.0)], "Division by zero"),
        ):
            self.assertIsNotNone(lost(expected, found))


if __name__ == "__main__":
    unittest.main()
