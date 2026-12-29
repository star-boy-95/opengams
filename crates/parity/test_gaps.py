"""The fallback list accounts for every missing observation exactly once."""

import unittest

import gaps


class FallbackReport(unittest.TestCase):
    def test_count_only_stopped_jobs_and_separate_missing_observations(self):
        counts = {}
        row = {"status": "unsupported", "reason": "4: unconfirmed IPOPT status 6"}
        gaps.count(
            "tests",
            [row, dict(row, status="different"), dict(row, status="equal")],
            counts,
        )
        gaps.count("random", [row], counts)
        gaps.count(
            "public",
            [dict(row, oracle_failure="TimeoutError"), dict(row, reason="unfamiliar")],
            counts,
        )
        self.assertEqual(sum(counter.total() for counter in counts.values()), 4)
        note = gaps.note(counts)
        self.assertIn("IPOPT termination** — 2 (random 1, tests 1)", note)
        self.assertIn("Missing Python observation** — 1", note)
        self.assertIn("Other engine gaps** — 1", note)

    def test_private_and_user_supplied_text_never_enters_the_report(self):
        counts = {}
        row = {"status": "unsupported", "reason": "7: requested solver sentinel"}
        gaps.count("manage", [row], counts)
        gaps.count("tests", [row, dict(row, reason="sentinel")], counts)
        note = gaps.note(counts)
        self.assertNotIn("sentinel", note)
        self.assertIn("Private workflow", note)
        self.assertIn("Solver routing", note)
