"""MANAGE-WB's baseline run.gms for Ghana, 2015-2050, against the GAMS reference run.

BaselineTests needs private files that are never part of this repository, and is skipped without them:
  OPENGAMS_MANAGE_WB_DIR   a patched MANAGE-WB checkout (the test works on a copy)
  OPENGAMS_MANAGE_KIT_DIR  reference/macro.csv, reference/sector_output_xp.csv and
                           reference/BaseBridge_GHA_GTAP_9.xlsx from the same GAMS run

The run starts from the bridge file of the reference, because the QCP that balances the SAM is so flat
that solvers stop at visibly different points (see docs/ROADMAP.md). test_m4_gtapsam.py
covers that step. The other classes are synthetic and always run.
"""

from __future__ import annotations

import csv
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from opengams import _backend, run_gams
from opengams.gdx.exchange import open_data
from opengams.ir import (
    EqSense, EquationIR, ModelStatus, ObjSense, OptimizationProblem, ProblemType, SolveStatus, VariableIR, row_violations,
)
from opengams.lang.runtime import GAMSRuntime
from opengams.solvers.ipopt import IPOPTSolver
from opengams.solvers.registry import SolverRegistry, solve_problem

RUST = _backend.select()[1] is not None  # the engine of run_gams and GAMSRuntime here
SOURCE = os.environ.get("OPENGAMS_MANAGE_WB_DIR", "")
KIT = os.environ.get("OPENGAMS_MANAGE_KIT_DIR", "")
REFERENCE = Path(KIT) / "reference"
BRIDGE = "BaseBridge_GHA_GTAP_9.xlsx"
HAS_OPENPYXL = importlib.util.find_spec("openpyxl") is not None
MISSING = [
    *(["ipopt"] if not IPOPTSolver().is_available() else []),
    *(["openpyxl"] if not HAS_OPENPYXL else []),
]
YEARS = [str(year) for year in range(2015, 2051)]


@unittest.skipUnless(SOURCE and KIT, "OPENGAMS_MANAGE_WB_DIR and OPENGAMS_MANAGE_KIT_DIR are not both set")
@unittest.skipUnless((REFERENCE / BRIDGE).is_file(), f"the kit has no reference/{BRIDGE}")
@unittest.skipIf(MISSING, f"not installed: {', '.join(MISSING)}")
class BaselineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name) / "manage"
        shutil.copytree(SOURCE, cls.root, ignore=shutil.ignore_patterns(".git", "GHA", "jre-*"))
        # the data step also writes the land and emission data and the shock files run.gms reads
        cls.run_task("gtapSamV6.gms", "Prepare GTAP SAM", "Version=gtapData9", "regName=GHA", "QCPSolver=IPOPT")
        shutil.copyfile(REFERENCE / BRIDGE, cls.root / "reg" / "GHA" / BRIDGE)
        cls.ctx = cls.run_task(
            "run.gms", "Baseline", "RegGtapName=GHA", "bridgeFile=BaseBridge_GHA_GTAP_9", "lastYear=2100",
            "lastSimYear=2050", "shk_file=none", "nlpSolver=ipopt")
        cls.data = open_data(str(cls.root / "res" / "GHA" / "GHA_BaU.gdx"))
        cls.addClassCleanup(cls.data.close)

    @classmethod
    def run_task(cls, program, *settings):
        subprocess.run([sys.executable, "mac/settings.py", *settings], cwd=cls.root, check=True)
        runtime = GAMSRuntime(base_dir=str(cls.root), filename=program, allow_exec=True)
        return runtime.run_source((cls.root / program).read_text(encoding="utf-8", errors="replace"))

    def levels(self, name):
        return {tuple(label.lower() for label in key): record[0]
                for key, record in self.data.load(name).records.items()}

    def reference(self, name):
        with open(REFERENCE / name, newline="", encoding="utf-8") as handle:
            rows = [row for row in csv.DictReader(handle) if row["run"] == "BaU"]
        self.assertEqual(sorted({row["year"] for row in rows}), ["2014", *YEARS])
        return rows

    def assertClose(self, pairs, tolerance):
        """``pairs`` maps a label to (value, reference)."""
        off = {label: abs(value - expected) / abs(expected) for label, (value, expected) in pairs.items()}
        bad = sorted((label for label in off if not off[label] < tolerance), key=off.get, reverse=True)
        self.assertEqual(bad, [], "; ".join(f"{label}: relative error {off[label]:.2e}" for label in bad[:10]))

    def test_every_year_solves(self):
        solves = [s for s in self.ctx.solves if s.model_name.startswith("cge_")]
        self.assertEqual([s.problem.equations[0].indices[-1] for s in solves], YEARS)  # one attempt each
        for year, solve in zip(YEARS, solves):
            with self.subTest(year):
                self.assertEqual((solve.problem.num_eqs, solve.problem.num_vars), (9452, 9452))
                self.assertEqual((solve.result.solve_status, solve.result.model_status),
                                 (SolveStatus.NORMAL_COMPLETION, ModelStatus.SOLVED))
                self.assertEqual(row_violations(solve.problem, solve.result.primal), [])

    def test_infeasible_emission_inventory_does_not_stop_the_run(self):
        names = [s.model_name for s in self.ctx.solves]
        self.assertEqual(names.count("m_ghginv"), 1)
        solve = self.ctx.solves[names.index("m_ghginv")]
        self.assertFalse(solve.result.has_feasible_solution)
        self.assertGreater(self.ctx.models["m_ghginv"].results["numinfes"], 0)
        self.assertLess(names.index("m_ghginv"), len(names) - 36)

    def test_macro_results(self):
        rows = self.reference("macro.csv")
        for name in ("rgdpmp", "gdpmp", "er"):
            with self.subTest(name):
                levels = self.levels(name)
                self.assertClose({row["year"]: (levels[row["year"],], float(row[name])) for row in rows}, 1e-4)

    def test_sector_output(self):
        levels = self.levels("xp")
        pairs = {
            f"{row['activity']} {row['year']}": (levels[row["activity"].lower(), row["year"]], float(row["level"]))
            for row in self.reference("sector_output_xp.csv") if float(row["level"]) > 1e-6
        }
        self.assertGreater(len(pairs), 1800)
        self.assertClose(pairs, 1e-3)


class FailedSolveTests(unittest.TestCase):
    """The control flow of run.gms: a failed solve is data for the program, not the end of it."""

    def value(self, ctx, name, *key):
        return ctx.params[name.lower()].get(key)

    def test_infeasible_solve_leaves_a_point_the_program_goes_on_with(self):
        # like m_ghgInv: the bound on v keeps row "b" far below its inventory
        ctx = run_gams("""
Sets g / a, b /, t / 1*3 /;
Parameters inv(g) / a 2, b 0.2 /, c(g) / a 1, b 2e-5 /, scaled(g), out(t), ghgStat, ghgInfes, stat(t);
Variables pen, y;  Positive Variable v(g);
v.up(g) = 1000;  v.l(g) = 1;
Equations bal(g), obj, main;
bal(g)..  c(g)*v(g) =e= inv(g);
obj..     pen =e= sum(g, sqr(v(g) - 1));
Scalar level / 0 /;
main..    y =e= level;
Model ghg / bal, obj /, year / main /;
Solve ghg using nlp minimizing pen;
ghgStat = ghg.modelstat;  ghgInfes = ghg.numinfes;
scaled(g) = v.l(g)*c(g);
loop(t, level = ord(t);  Solve year using lp minimizing y;  out(t) = y.l;  stat(t) = year.modelstat;);
""")
        self.assertNotIn(self.value(ctx, "ghgStat"), (1.0, 2.0))
        self.assertGreaterEqual(self.value(ctx, "ghgInfes"), 1.0)
        self.assertLessEqual(self.value(ctx, "scaled", "b"), 0.02 + 1e-6)
        for year in "123":
            self.assertEqual((self.value(ctx, "out", year), self.value(ctx, "stat", year)), (float(year), 1.0))

    def test_model_without_a_solution_ends_at_the_default_limit_of_ipopt(self):
        for row, impossible in (
            ("x + y =e= 3", True), ("x + y =g= 3", True), ("-x - y =l= -3", True), ("x + y =l= 3", False),
            ("x + y =e= 2", False), ("x + t =e= 3", False),
            ("1e6*x =e= -0.00005", False),  # holds just outside the bound of x, where solvers accept points
            ("x + 1e16 + 1 - 1e16 =e= 2", False),  # collecting the terms loses the 1
            ("((1e22 + 1e6) - 1e22)*w + x =e= -0.00005", False),  # and here w, which holds just below 0
            ("x + f =e= 3", True),
        ):
            text = (f"Variables z,t,f; Positive Variables x,y,w; x.up=1; y.up=1; f.fx=1; Equations o,e; o.. z =e= sqr(x-1)+exp(y)+sqr(t);"
                    f"e.. {row}; Model m /all/; m.iterlim=90000; Solve m using nlp minimizing z;")
            limits = []
            solve = SolverRegistry._solve

            def spy(registry, problem, name):
                limits.append(problem.options["iterlim"])
                return solve(registry, problem, name)

            with self.subTest(row), mock.patch.object(SolverRegistry, "_solve", spy):
                result = run_gams(text, solver="ipopt" if IPOPTSolver().is_available() else "auglag").solves[-1].result
                if not RUST:  # the limit for the first solver, which only the Python engine shows
                    self.assertEqual(limits[0], 3000 if impossible else 90000)
                self.assertEqual("e cannot hold within the bounds" in result.message, impossible)
                self.assertFalse(impossible and result.has_feasible_solution)

    def test_first_limit_depends_on_the_options_of_ipopt(self):
        problem = OptimizationProblem(
            "m", ProblemType.NLP, ObjSense.MIN, "z", 0, [VariableIR(0, "z", ()), VariableIR(1, "x", (), lower=0, upper=1)],
            [EquationIR(0, "e", (), EqSense.EQ, linear_coeffs={1: 1.0}, rhs=3.0)], options={"iterlim": 90000})
        for options, limit in (({}, 3000), ({"ipopt_options": {}}, 90000)):
            with self.subTest(options), mock.patch.object(SolverRegistry, "_solve", side_effect=StopIteration) as solve:
                with self.assertRaises(StopIteration):
                    solve_problem(replace(problem, options={**problem.options, **options}), solver_name="ipopt")
                self.assertEqual(solve.call_args.args[0].options["iterlim"], limit)

    def test_retry_loop_repeats_only_the_years_that_failed(self):
        # run.gms: loop(iter $ (solvestat or modelstat report a failure), solve ...) inside the loop over years
        ctx = run_gams("""
Sets t / 1*4 /, iter / i1*i5 /;
Parameters tries(t), first(t), last(t), out(t);
Scalar cap;
Variables z, x;  Equations o, need;
x.lo = 0;
o..     z =e= x;
need..  x =g= 5;
Model m / all /;
loop(t,
   m.modelstat = 4;
   x.up = 10 - 8$(mod(ord(t), 2) = 0);
   loop(iter $ (m.modelstat <> 1),
      Solve m using lp minimizing z;
      if (ord(iter) = 1, first(t) = m.modelstat);
      tries(t) = ord(iter);  last(t) = m.modelstat;
      x.up = 10;
   );
   out(t) = x.l;
);
""")
        got = [[self.value(ctx, name, year) for year in "1234"] for name in ("tries", "last", "out")]
        self.assertEqual(got, [[1, 2, 1, 2], [1, 1, 1, 1], [5, 5, 5, 5]])
        self.assertIn(self.value(ctx, "first", "2"), (4.0, 19.0))
        self.assertEqual(len(ctx.solves), 6)


@unittest.skipUnless(HAS_OPENPYXL, "needs openpyxl")
class BridgeFileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)

    def test_empty_label_in_a_header_level_survives_the_workbook(self):
        # gtapSamV6.gms writes actPar(a,"depr","") with a blank second header, run.gms reads it back
        ctx = run_gams("""
Set a / a1, a2 /;
Parameter actPar(a,*,*), back(a,*,*), depr(a);
actPar(a,"va","old") = ord(a);
actPar(a,"depr","")  = ord(a)/100;
execute_unload 'out.gdx', actPar;
execute 'gdxxrw i=out.gdx o=book.xlsx par=actPar rng=actPar!A1 rdim=1 cdim=2';
execute 'gdxxrw i=book.xlsx o=in.gdx par=back rng=actPar!A1 rdim=1 cdim=2';
execute_load 'in.gdx', back;
depr(a) = back(a,"depr","");
""", base_dir=str(self.dir), allow_exec=True)
        self.assertEqual(dict(ctx.params["back"].values), dict(ctx.params["actpar"].values))
        self.assertEqual([ctx.params["depr"].get((a,)) for a in ("a1", "a2")], [0.01, 0.02])


if __name__ == "__main__":
    unittest.main()
