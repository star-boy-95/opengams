"""Keep the programs of the economic-model group fixed and complete."""

import unittest
from collections import Counter

import economic_models


class EconomicModels(unittest.TestCase):
    def test_programs_are_reproducible_and_named_once(self):
        first = list(economic_models.cases())
        self.assertEqual(first, list(economic_models.cases()))
        names = [name for name, _, _ in first]
        self.assertEqual(len(set(names)), len(names))
        counts = Counter(name.split(".")[0] for name in names)
        self.assertEqual((counts["programs"], counts["reduced"]), (41, 5))
        self.assertEqual((counts["fault"], counts["semicolon"]), (27, 1922))
        for shape, seeds in economic_models.SEEDS.items():
            skipped = sum(n.startswith(shape + ".") for n in economic_models.ENDLESS)
            self.assertEqual(counts[shape], seeds - skipped)

    def test_no_program_starts_other_programs(self):
        for _, job, folder in economic_models.cases():
            self.assertIsNone(folder)
            self.assertNotIn("allow_exec", job["options"])


if __name__ == "__main__":
    unittest.main()
