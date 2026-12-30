"""Reproduce the review series and protect its independent mathematical check."""

import unittest
from collections import Counter

from random_models import REVIEW, check_cancellation, review
from reference import observe


class ReviewPrograms(unittest.TestCase):
    def test_seed_balance_and_distinct_inputs(self):
        counts = Counter()
        sources = set()
        for seed in range(5000):
            name, job = review(seed)
            self.assertEqual((name, job), review(seed))
            counts[name.split(".")[0]] += 1
            sources.add(job["source"])
            self.assertFalse(job["options"]["allow_file_io"])
            self.assertNotIn("allow_exec", job["options"])
        self.assertEqual(len(sources), 5000)
        self.assertEqual(len(counts), len(REVIEW))
        self.assertEqual(set(counts.values()), {625})

    def test_exercise_each_shape_instead_of_stopping_in_the_parser(self):
        for seed in range(len(REVIEW)):
            name, job = review(seed)
            result, _ = observe(job)
            if name.startswith("subscript.") or "1/0" in job["source"]:
                self.assertEqual(result["error"]["message"], "Division by zero")
            else:
                self.assertIn("state", result, name)
                self.assertNotIn("error", result, name)

    def test_wrong_matching_optima_cannot_escape_the_audit(self):
        def result(status, z):
            return {"solves": [{"model_status": status, "objective": z}]}

        for seed, maximum in [(5, 61031), (21, 0)]:
            name, job = review(seed)
            self.assertNotIn("maximum", job)
            wrong = result(1, 0 if maximum else 1)
            audit = check_cancellation(name, wrong, wrong)
            self.assertEqual(
                audit, {"maximum": maximum, "python": "wrong", "rust": "wrong"}
            )
            audit = check_cancellation(name, result(1, maximum), result(7, None))
            self.assertEqual(audit["python"], "correct")
            self.assertEqual(audit["rust"], "withheld")
            self.assertEqual(
                check_cancellation(name, wrong, result(4, None))["rust"], "wrong"
            )
        self.assertIsNone(check_cancellation("circular.6", {}, {}))
