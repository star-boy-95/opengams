"""Regression cases for independent solve-claim accounting."""

import unittest

from claims import audit


def records(*statuses):
    return {
        "solves": [
            {"model": "m", "line": 3, "type": "lp", "model_status": n} for n in statuses
        ]
    }


class ClaimTests(unittest.TestCase):
    def test_partial_runs_and_local_optima(self):
        ref = dict(records(1, 7, 8, 2), error={})
        rust = dict(records(1, 2, 1, 1, 16), unsupported={})
        self.assertEqual(
            audit(ref, rust),
            {"wrong": [2, 3, 5], "incumbents": [], "stronger": [4], "negative": []},
        )

    def test_no_result_is_not_a_refusal(self):
        self.assertIsNone(audit({"failure": "timeout"}, records(1)))
        self.assertEqual(audit(dict(records(), error={}), records(1))["wrong"], [1])
        self.assertEqual(audit(records(1, 7), records(8, 8))["incumbents"], [2])

    def test_negative_verdicts_need_confirmation(self):
        ref = records(7, 5, 1, 4, 3, 19)
        rust = records(5, 4, 10, 3, 18, 7)
        self.assertEqual(audit(ref, rust)["negative"], [1, 3, 4])

    def test_different_solve_has_no_corresponding_certificate(self):
        ref = records(16)
        ref["solves"][0]["line"] = 4
        self.assertEqual(audit(ref, records(16))["wrong"], [1])
