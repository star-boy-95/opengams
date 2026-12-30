"""Check what counts as a lost verdict, and that a seed fixes its program."""

import unittest

from ordinary_models import KINDS, lost, source


class OrdinaryModelTests(unittest.TestCase):
    def test_programs_depend_only_on_kind_and_seed(self):
        programs = [source(kind, seed) for kind in KINDS for seed in range(20)]
        again = [source(kind, seed) for kind in KINDS for seed in range(20)]
        self.assertEqual(programs, again)
        self.assertEqual(len(set(programs)), len(programs))

    def test_withheld_and_contradicted_verdicts_are_lost(self):
        ref = (1, 2.0, "")
        self.assertIsNone(lost(ref, (1, 2.0, "")))
        self.assertIsNotNone(lost(ref, (8, 2.0, "")))
        self.assertIsNotNone(lost(ref, (1, 2.1, "")))
        self.assertIsNotNone(lost(ref, (None, None, "Unsupported")))
        # The reference states nothing, or less than the candidate.
        self.assertIsNone(lost((7, 2.0, ""), (5, None, "")))
        self.assertIsNone(lost((8, 2.0, ""), (1, 2.0, "")))


if __name__ == "__main__":
    unittest.main()
