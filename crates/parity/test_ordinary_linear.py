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
