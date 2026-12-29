"""The application must still evaluate failed and superseded attempts."""

import unittest
from types import SimpleNamespace

from manage_replay import changed, summary, targets

from opengams.manage.runner import _failed_solve


def record(*, success, year=None):
    return SimpleNamespace(
        result={
            "year": year,
            "model_name": "simulation",
            "num_eqs": 3,
            "num_vars": 3,
            "model_status_code": 16 if success else 13,
            "solve_status_code": 1 if success else 2,
            "primal_violations": 0 if success else 2,
            "has_feasible_solution": success,
        }
    )


class NativeReports(unittest.TestCase):
    def test_application_checks_and_auxiliary_problems(self):
        failed = record(success=False)
        self.assertTrue(summary(failed, step="baseline")["auxiliary"])
        data = summary(failed, step="data")
        self.assertFalse(data["auxiliary"])
        self.assertEqual(data["num_infes"], 2)
        self.assertEqual(_failed_solve([data]), 0)
        solved = summary(record(success=True), step="data")
        self.assertEqual(solved["model_status"], "SOLVED")
        self.assertEqual(
            _failed_solve([data, solved]), 0
        )  # No year to link the attempts
        annual = summary(record(success=False, year="2021"), step="baseline")
        self.assertEqual(_failed_solve([annual]), 0)
        retry = summary(record(success=True, year="2021"), step="baseline")
        self.assertIsNone(_failed_solve([annual, retry]))
        self.assertNotIn("step", failed.result)

    def test_tighter_solver_options_do_not_leak_into_annual_solves(self):
        project = SimpleNamespace(sam_tol=1e-10, sam_constr_viol_tol=1e-9)
        self.assertEqual(targets("data", project)["*"]["tol"], 1e-10)
        baseline = targets("baseline", project)
        self.assertNotIn("*", baseline)
        self.assertEqual(baseline["sam"]["constr_viol_tol"], 1e-9)

    def test_output_hashes_include_unlinks(self):
        self.assertEqual(
            changed({"old": "a", "same": "b"}, {"new": "c", "same": "b"}),
            {"new": "c", "old": None},
        )
