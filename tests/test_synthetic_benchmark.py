"""Check the public multi-year CNS benchmark without a timing threshold."""

import unittest
from math import inf
from pathlib import Path

from opengams import ModelStatus, SolveStatus, run_gams
from opengams.errors import EvaluationError
from opengams.solvers.ipopt import IPOPTSolver


BENCHMARK = Path(__file__).resolve().parents[1] / "scripts" / "benchmarks" / "synthetic.gms"


class TestSyntheticBenchmark(unittest.TestCase):
    @unittest.skipUnless(IPOPTSolver().is_available(), "IPOPT not installed")
    def test_three_large_cns_solves(self):
        ctx = run_gams(BENCHMARK.read_text(), solver="ipopt")
        self.assertEqual(len(ctx.solves), 3)
        for year, solve in enumerate(ctx.solves, start=1):
            with self.subTest(year=year):
                self.assertEqual(solve.result.solver_name, "ipopt")
                self.assertEqual(solve.result.solve_status, SolveStatus.NORMAL_COMPLETION)
                self.assertEqual(solve.result.model_status, ModelStatus.SOLVED)
                self.assertEqual(solve.problem.num_vars, 9200)
                self.assertEqual(solve.problem.num_eqs, 9200)
                self.assertEqual(solve.problem.num_nonzeros, 18400)
                self.assertTrue(all(v.lower == -inf and v.upper == inf for v in solve.problem.variables))
                self.assertLessEqual(ctx.params["error"].get((f"y{year}",)), 1e-6)

    def test_missing_solve_aborts(self):
        source = BENCHMARK.read_text().replace("    solve synthetic using cns;", "")
        with self.assertRaisesRegex(EvaluationError, "Synthetic CNS year failed"):
            run_gams(source, solver="ipopt")

    @unittest.skipUnless(IPOPTSolver().is_available(), "IPOPT not installed")
    def test_wrong_dimensions_abort_after_successful_solve(self):
        source = BENCHMARK.read_text().replace("s1*s4600", "s1*s2")
        with self.assertRaisesRegex(EvaluationError, "Synthetic CNS year has wrong dimensions"):
            run_gams(source, solver="ipopt")

    @unittest.skipUnless(IPOPTSolver().is_available(), "IPOPT not installed")
    def test_failed_solve_aborts(self):
        source = BENCHMARK.read_text().replace("s1*s4600", "s1*s2")
        source = source.replace("option cns = ipopt;", "option cns = ipopt; synthetic.iterlim = 0;")
        with self.assertRaisesRegex(EvaluationError, "Synthetic CNS year failed"):
            run_gams(source, solver="ipopt")
