"""Check that the equilibrium models stay the same and how solves are counted."""

import hashlib
import unittest

from cge_models import SETS, note, outcome, source


def solve(model, status=1):
    return {"model_status": model, "solve_status": status}


class CgeModelTests(unittest.TestCase):
    def test_programs_stay_the_same(self):
        # The counts in PARITY.md belong to exactly these programs.
        digest = hashlib.sha256()
        for (size, solver), count in SETS.items():
            for k in range(count):
                digest.update(source(size, solver, k).encode())
        self.assertEqual(digest.hexdigest(), "04822beda5e037aa09bbeae78af9ece2e656a61c467bd35a155eaeddc0781583")

    def test_only_confirmed_solves_with_a_known_base_are_placed(self):
        run = {
            "solves": [solve(1), solve(16), solve(7, 4), solve(1)],
            "state": {
                "params": {
                    "err1": {"records": [[[], 1e-9]]},
                    "err2": {"records": [[[], 0.2]]},
                    "err3": {"records": [[[], 0.5]]},
                }
            },
        }
        found = outcome(run)
        self.assertEqual(found, {"confirmed": 3, "base": 1, "elsewhere": 1})
        self.assertEqual(outcome({"error": {}}), {})
        text = note([{"known": {"python": found, "rust": {}}}])
        self.assertIn("Python confirms 3 solves, 1 of them at the known base", text)
        self.assertIn("Rust confirms 0 solves", text)


if __name__ == "__main__":
    unittest.main()
