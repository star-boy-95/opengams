"""Macro SAM estimation, sensitivity analysis with random draws, and Excel shock files.

Every model and workbook here is synthetic. They use the constructs of MANAGE-WB's SAMest.gms, run_sens.gms and
fromFrEndExcel.inc, none of its code or data.
"""

from __future__ import annotations

import importlib.util
import math
import os
import random
import tempfile
import types
import unittest
import zipfile
from pathlib import Path
from statistics import NormalDist, fmean, median
from unittest import mock

from opengams import _backend
from opengams.errors import EvaluationError, LexError, NotSupportedError, OpenGAMSError, ParseError
from opengams.gdx.binary import GdxFile, write_gdx
from opengams.gdx.connect import parse_yaml, run_block
from opengams.gdx.model import EPS, GdxSymbol, is_eps
from opengams.gdx.ogdx import context_to_ogdx_dict, export_symbol_csv
from opengams.ir import ModelStatus, misjudged_rows, row_violations
from opengams.lang import evaluator
from opengams.lang.external import _gams_command, start_command
from opengams.lang.lhs import parse_input, run_lhs, sample
from opengams.lang.parser import parse_gams
from opengams.lang.preprocessor import Preprocessor, preprocess_gams
from opengams.lang.runtime import GAMSRuntime
from opengams.solvers.ipopt import IPOPTSolver
from opengams.solvers.registry import SolverRegistry
from opengams.studio.server import handle_run_request

RUST = _backend.select()[1] is not None  # the engine of run_gams and GAMSRuntime here


def has(*modules):
    return all(importlib.util.find_spec(module) for module in modules)


HAS_OPENPYXL, HAS_IPOPT = has("openpyxl"), IPOPTSolver().is_available()


class WorkDir(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name).resolve()

    def write(self, name, text):
        (self.dir / name).parent.mkdir(parents=True, exist_ok=True)
        (self.dir / name).write_text(text, encoding="utf-8")

    def read(self, name):
        return (self.dir / name).read_text(encoding="utf-8")

    def runtime(self, source, **options):
        options = {"allow_exec": True, "base_dir": str(self.dir), **options}
        runtime = GAMSRuntime(**options)
        runtime.run_source(source)
        return runtime

    def gams(self, source, **options):
        return self.runtime(source, **options).ctx

    def values(self, ctx, name):
        return dict(ctx.params[name].values)

    def workbook(self, name, sheets):
        """Sheets as {title: rows}; a cell may hold a formula."""
        import openpyxl

        book = openpyxl.Workbook()
        book.remove(book.active)
        for title, rows in sheets.items():
            sheet = book.create_sheet(title)
            for row in rows:
                sheet.append(row)
        (self.dir / name).parent.mkdir(parents=True, exist_ok=True)
        book.save(self.dir / name)


# ---------------------------------------------------------------------------
# 1. Macro SAM estimation
# ---------------------------------------------------------------------------

# Accounts: activities, commodities, value added, households. The proto SAM is off balance; the estimation keeps the
# column shares of activities close to their values, meets macro totals, and balances rows and columns. A second
# problem splits an activity in two, near given shares, so that the split SAM balances and adds up to the first.
BALANCE = """
Alias (i,j), (s,ss,s2,s3);
Parameter total(i), share(i,j);
total(j) = sum(i, proto(i,j));
share(i,j)$(act(j) and proto(i,j)) = proto(i,j) / total(j);
Set cell(i,j); cell(i,j)$proto(i,j) = yes;
Variables x(i,j), a(i,j), y(i), e(i,j), hpd;
Equations shr(i,j), flow(i,j), col(j), row(i), mac(m), obj;
shr(cell(i,j))$act(j)..       a(i,j) =e= share(i,j) + e(i,j);
flow(cell(i,j))..             x(i,j) =e= a(i,j)*y(j)$act(j) + (proto(i,j) + e(i,j))$(not act(j));
col(j)..                      y(j) =e= sum(cell(i,j), x(i,j));
row(i)..                      y(i) =e= sum(cell(i,j), x(i,j));
mac(m)..                      sum(mmap(m,cell), x(cell)) =e= macro(m);
obj..  hpd =e= sum(cell(i,j), sqr(e(i,j) / (share(i,j)$act(j) + proto(i,j)$(not act(j)))));
Model balance / shr, flow, col, row, mac, obj /;
x.l(cell) = proto(cell); a.l(i,j) = share(i,j); y.l(i) = total(i); y.lo(i) = 1;
x.fx(i,j)$(not cell(i,j)) = 0;
balance.holdfixed = 1; balance.optfile = 2;
Solve balance using nlp minimizing hpd;

Parameter ce(i,j), gap(i); ce(i,j) = x.l(i,j);
gap(i) = sum(j, ce(i,j) - ce(j,i));
abort $ (smax(i, abs(gap(i))) gt 1e-4) "Not balanced, line %system.incline%", gap;
display $ card(gap) "Largest imbalance of the balanced SAM", gap;

Parameter dis(s,ss), spl(i,s,j,ss);
spl(i,s,j,ss)$(is(i,s) and is(j,ss)) = eps + 1$(not own(i,s,j,ss)) + own(i,s,j,ss);
spl(i,s,j,ss)$spl(i,s,j,ss) = spl(i,s,j,ss) / sum((s2,s3)$(is(i,s2) and is(j,s3)), spl(i,s2,j,s3));
dis(s,ss) = sum((i,j)$(is(i,s) and is(j,ss)), ce(i,j) * spl(i,s,j,ss));
Variable v(s,ss); Equations agg(i,j), bal(s), near;
agg(i,j)..  ce(i,j) =e= sum((s,ss)$(is(i,s) and is(j,ss)), v(s,ss));
bal(s)..    sum(ss, v(s,ss)) =e= sum(ss, v(ss,s));
near..      hpd * (sum((s,ss)$(v.range(s,ss) ne 0), 1) + 1e-10)
            =e= sum((s,ss)$(v.range(s,ss) ne 0), sqr((v(s,ss) - dis(s,ss)) / (dis(s,ss) + 1e-6)));
Model split / agg, bal, near /;
v.l(s,ss) = dis(s,ss); v.lo(s,ss) = 0; v.fx(s,ss)$(not dis(s,ss)) = 0;
split.holdfixed = 1; split.tolinfeas = 1e-5;
option qcp = ipopt;
Solve split using QCP minimizing hpd;
Parameter fin(s,ss); fin(s,ss) = v.l(s,ss);
"""
SAM_SETS = """
Set i / agr, ind, food, good, va, hh /, act(i) / agr, ind /, m / gdp, cons /;
Set mmap(m,i,i) / gdp.va.(agr,ind), cons.(food,good).hh /;
Set s / agr1, agr2, ind, food, good, lab, cap, hh /;
Set is(i,s) / agr.(agr1,agr2), ind.ind, food.food, good.good, va.(lab,cap), hh.hh /;
"""
SAM_DATA = """
Table proto(i,i)
       agr  ind  food  good  va   hh
agr              60
ind                    92
food   8    10                    45
good   12   30                    48
va     41   49
hh                           93           ;
Parameter macro(m) / gdp 90, cons 90 /;
Parameter own(i,s,i,s) / agr.agr1.food.food 0.7, agr.agr2.food.food 0.3, va.lab.agr.agr1 0.5, va.cap.agr.agr1 0.2,
                         va.lab.agr.agr2 0.1, va.cap.agr.agr2 0.2, food.food.agr.agr1 0.6, food.food.agr.agr2 0.4 /;
"""


class SamEstimation(WorkDir):
    def check(self, source):
        # without IPOPT, the built-in solver stops at a feasible point
        solver, statuses = ("ipopt", (ModelStatus.OPTIMAL, ModelStatus.LOCALLY_OPTIMAL)) if HAS_IPOPT else (
            "auglag", (ModelStatus.OPTIMAL, ModelStatus.LOCALLY_OPTIMAL, ModelStatus.INTERMEDIATE_NONOPTIMAL))
        solve_model = SolverRegistry.solve

        def solve_and_check(registry, problem, solver_name=None):  # the equations as written are known only at the solve
            result = solve_model(registry, problem, solver_name)
            self.assertEqual(misjudged_rows(problem, result.primal), [], "a solver would lose its verdict")
            return result

        with mock.patch.object(SolverRegistry, "solve", solve_and_check):
            ctx = self.gams(source, forced_solver=solver)
        self.assertEqual([(s.model_name, s.problem.num_eqs, s.problem.num_vars) for s in ctx.solves],
                         [("balance", 32, 35), ("split", 20, 20)])  # as GAMS generates them
        for solve in ctx.solves:
            self.assertIn(solve.result.model_status, statuses, solve.result.message)
            self.assertEqual(row_violations(solve.problem, solve.result.primal, 1e-5), [])
        ce, fin = self.values(ctx, "ce"), self.values(ctx, "fin")
        if HAS_IPOPT:  # the solution of GAMS 55.2 with IPOPT
            for solve, objective in zip(ctx.solves, (0.00460926, 0.00218104)):
                self.assertAlmostEqual(solve.result.objective_value, objective, places=7)
            for key, cell in ((("agr1", "food"), 40.16253382), (("lab", "agr2"), 3.95357204), (("good", "ind"), 30.46567564)):
                self.assertAlmostEqual(fin[key], cell, places=3)
        parts = {"agr": ("agr1", "agr2"), "va": ("lab", "cap")}
        for (row, col), value in ce.items():
            total = sum(fin.get((r, c), 0.0) for r in parts.get(row, (row,)) for c in parts.get(col, (col,)))
            self.assertAlmostEqual(total, value, places=4)
        for account in {label for key in fin for label in key}:
            paid, received = (sum(v for key, v in fin.items() if key[at] == account) for at in (0, 1))
            self.assertAlmostEqual(paid, received, places=4, msg=account)
        self.assertAlmostEqual(ce["va", "agr"] + ce["va", "ind"], 90, places=4)
        self.assertAlmostEqual(ce["food", "hh"] + ce["good", "hh"], 90, places=4)
        self.assertLess(max(abs(fin[key] / value - 1) for key, value in self.values(ctx, "dis").items() if value > 1), 0.6)
        return ctx

    def test_balancing_and_split(self):
        ctx = self.check(SAM_SETS + SAM_DATA + BALANCE)
        self.assertIn("Largest imbalance of the balanced SAM", [d.data for d in ctx.displays])

    @unittest.skipUnless(HAS_OPENPYXL, "openpyxl not installed")
    def test_from_workbook_to_workbook(self):
        """The whole workflow: index sheet, duplicates, $loaddc, both solves, and the SAM back into the workbook."""
        labels = ["agr", "ind", "food", "good", "va", "hh"]
        cells = {("agr", "food"): 60, ("ind", "good"): 92, ("food", "agr"): 8, ("food", "ind"): 10, ("food", "hh"): 45,
                 ("good", "agr"): 12, ("good", "ind"): 30, ("good", "hh"): 48, ("va", "agr"): 41, ("va", "ind"): 49,
                 ("hh", "va"): 93}
        self.workbook("reg/XY/sam.xlsx", {
            "Layout": [["accounts of the SAM"], [], [], ["type", "symbol", "range", "rdim", "cdim", "values"],
                       ["set", "act", "sets!A1", 1, 0, "nodata"], ["par", "proto", "SAM!B2", 1, 1],
                       ["par", "macro", "macro!A1", 1, 0], ["par", "own", "shares!A1", 4, 0]],
            "sets": [["agr"], ["ind"], ["agr"]],  # a duplicate, which maxDupeErrors tolerates
            "SAM": [[], [None, None, *labels]] + [[None, r, *(cells.get((r, c)) for c in labels)] for r in labels],
            "macro": [["gdp", 90], ["cons", "=100-10"]],
            "shares": [["agr", "agr1", "food", "food", 0.7], ["agr", "agr2", "food", "food", 0.3],
                       ["va", "lab", "agr", "agr1", 0.5], ["va", "cap", "agr", "agr1", 0.2],
                       ["va", "lab", "agr", "agr2", 0.1], ["va", "cap", "agr", "agr2", 0.2],
                       ["food", "food", "agr", "agr1", 0.6], ["food", "food", "agr", "agr2", 0.4]]})
        ctx = self.check(SAM_SETS.replace(", act(i) / agr, ind /", ", act(i)") + """
$onEmbeddedCode Python:
    import os
    os.environ["GTAP_SAM"] = "on" if "GTAP" in "%system.fn%_book" else "off"
$offEmbeddedCode
Parameter proto(*,*), macro(m), own(i,*,i,*);
$setglobal reg XY
$call "GDXXRW i=reg/%reg%/sam.xlsx o=reg/%reg%/sam.gdx index=Layout!A4 MaxDupeErrors = 100"
$gdxin "reg/%reg%/sam.gdx"
$loaddc act proto macro own
$gdxin
""" + BALANCE + """
execute_unload "%gams.scrdir%samFin.gdx" fin;
$ifthen not "%sysEnv.GTAP_SAM%"=="on"
execute 'GDXXRW.EXE input=%gams.scrdir%samFin.gdx O=reg/%reg%/bridge.xlsx par=fin rng=CE-SAM!A1 rdim=1 cdim=1';
$endif
""")
        import openpyxl

        sheet = openpyxl.load_workbook(self.dir / "reg/XY/bridge.xlsx")["CE-SAM"]
        rows = list(sheet.iter_rows(values_only=True))
        written = {(row[0], head): value for row in rows[1:] for head, value in zip(rows[0][1:], row[1:]) if value}
        expected = {key: value for key, value in self.values(ctx, "fin").items() if value}
        self.assertEqual(set(written), set(expected))
        for key, value in expected.items():
            self.assertAlmostEqual(written[key], value, places=9)

    def test_display_with_condition(self):
        ctx = self.gams("Set i / a /; Scalar n / 2 /;\ndisplay $ (n gt 5) 'no', n;\ndisplay $ card(i)\n  'yes', n;\ndisplay n;")
        self.assertEqual([d.data for d in ctx.displays], ["yes", 2.0, 2.0])

    def test_macro_parameters_in_quoted_text(self):
        """GAMS 55.2 treats quoted text in a macro like the rest: parameters are replaced, and every & goes."""
        for body, expected in (
            ("p('&tot&',&ac&p) = 1;", "p('total-i',ip) = 1;"), ('"&a&b n"', '"xy n"'), ('"A&a&-&b&"', '"xx-y"'),
            ('"3&a&z&"', '"3xz"'), ('"4&&a&&"', '"4x"'), ('"a b"', '"x y"'), ('"k_a 1a a1&"', '"k_a 1a a1"'),
        ):
            with self.subTest(body=body):
                text = preprocess_gams(f"$macro f(tot,ac,a,b) {body}\nf(total-i,i,x,y)").text
                self.assertEqual(text.split("\n")[1], expected)

    def test_eps_stays_eps_as_in_gams(self):
        """The split of a SAM marks shares of zero by EPS, and divides them by their sum."""
        ctx = self.gams("""
Set i / a, b /; Parameter p(i) / a eps, b 4 /, q(i), r(*), z(i) / a 3, b 5 /;
q(i)$p(i) = p(i) / 2;
r('product') = p('a') * 3;  r('swapped') = -3 * p('a');  r('sum') = sum(i$sameas(i,'a'), z(i)*p(i));
r('abs') = abs(p('a'));  r('max') = max(0, p('a'));  r('prod') = prod(i$sameas(i,'a'), p(i));
r('none') = 0 * p('a');  r('inf') = p('a') / inf;  r('round') = round(p('a'));  r('exp') = exp(p('a')) - 1;
""")
        self.assertTrue(is_eps(self.values(ctx, "q")[("a",)]))
        self.assertEqual({key[0] for key, value in self.values(ctx, "r").items() if is_eps(value)},
                         {"product", "swapped", "sum", "abs", "max", "prod"})


# ---------------------------------------------------------------------------
# 2. Random draws
# ---------------------------------------------------------------------------


def correlation(a, b):
    ma, mb = fmean(a), fmean(b)
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / math.sqrt(
        sum((x - ma) ** 2 for x in a) * sum((y - mb) ** 2 for y in b))


class LatinHypercube(WorkDir):
    def draw(self, dataset, n=200, options="", seed=7):
        data = parse_input(f"LHSTITL test\nLHSOBS {n}\nLHSRSEED {seed}\n{options}\nDATASET:\n{dataset}")
        return sample(data, random.Random(seed))

    def test_one_draw_in_each_stratum(self):
        """Stratification: the probabilities of the n draws fall into n different intervals of width 1/n."""
        unit, n = NormalDist(), 200
        a, b = unit.cdf(-2.0), unit.cdf(2.0)
        cases = {
            "x 1 UNIFORM 2 4": lambda v: (v - 2) / 2,
            "x LOGUNIFORM 1 100": lambda v: math.log(v) / math.log(100),
            "x 1 Normal 5 2": NormalDist(5, 2).cdf,
            "x TRUNCATED NORMAL 3 1 0.1 0.8": lambda v: (NormalDist(3, 1).cdf(v) - 0.1) / 0.7,  # quantiles
            "x 1 Bounded normal 1.00 0.10 0.80 1.20": lambda v: (unit.cdf((v - 1) / 0.1) - a) / (b - a),  # values
            "x TRIANGULAR 0 1 4": lambda v: v * v / 4 if v < 1 else 1 - (4 - v) ** 2 / 12,
            "x LOGNORMAL-N 0 0.5": lambda v: unit.cdf(math.log(v) / 0.5),
            "x EXPONENTIAL 2": lambda v: 1 - math.exp(-2 * v),
        }
        for line, cdf in cases.items():
            for options in ("", "lhsopts RANDOM PAIRING"):
                with self.subTest(line=line, options=options):
                    (column,) = self.draw(line, n, options)
                    self.assertEqual(sorted(int(cdf(v) * n + 1e-9 * (1 - 2 * cdf(v))) for v in column), list(range(n)))
        (column,) = self.draw("x UNIFORM 0 1", n, "LHSOPTS RANDOM SAMPLE")
        self.assertLess(len({int(v * n) for v in column}), n)

    def test_moments_bounds_and_error_factor(self):
        n = 2000
        normal, narrow, tail, skewed, factor = self.draw(
            "a NORMAL 10 2\nb BOUNDED NORMAL 0 1 -0.5 0.5\nc BOUNDED NORMAL 0 1 9 10\nd TRIANGULAR 1 1 4\n"
            "e LOGNORMAL 0.01 3.0", n, "LHSOPTS RANDOM PAIRING")
        self.assertAlmostEqual(fmean(normal), 10, places=2)
        self.assertTrue(-0.5 <= min(narrow) < -0.49 and 0.49 < max(narrow) <= 0.5)
        self.assertTrue(9 <= min(tail) < 9.001 and len(set(tail)) == n, "digits lost in the upper tail")
        self.assertAlmostEqual(fmean(skewed), 2, places=2)
        # the manual: a mean of 0.01 and an error factor of 3 are mu = -4.82818 and sigma = 0.667849
        self.assertAlmostEqual(math.log(median(factor)), -4.82818, places=3)

    def test_seed_and_pairing(self):
        lines = "a UNIFORM 0 1\nb NORMAL 0 1\nc TRIANGULAR 0 1 2"
        self.assertEqual(self.draw(lines), self.draw(lines))
        self.assertNotEqual(self.draw(lines), self.draw(lines, seed=8))
        worst = {}
        for option in ("RANDOM", "Restricted"):
            draws = [self.draw(lines, 30, f"lhsopts {option} PAIRING", seed) for seed in range(20)]
            worst[option] = max(abs(correlation(d[i], d[j])) for d in draws for i, j in ((0, 1), (0, 2), (1, 2)))
        self.assertLess(worst["Restricted"], 0.2)
        self.assertGreater(worst["RANDOM"], 0.3)
        one, two = self.draw("a UNIFORM 0 1\nb UNIFORM 0 1\nCORRELATE a b -0.7")
        self.assertAlmostEqual(correlation(one, two), -0.7, delta=0.07)
        with self.assertLogs("opengams", "WARNING") as logs:
            self.draw(lines, 3)
        self.assertIn("paired at random", logs.output[0])

    def test_invalid_input(self):
        for text, error, message in (
            ("LHSOBS 5\nDATASET:\nx GAMMA 1 2", NotSupportedError, "line 3.*GAMMA"),
            ("LHSOBS 5\nDATASET:\nx UNIFORM 1", OpenGAMSError, "2 parameter"),
            ("LHSOBS 5\nDATASET:\nx UNIFORM 2 1", OpenGAMSError, "not below"),
            ("LHSOBS 5\nDATASET:\nx NORMAL 1 0", OpenGAMSError, "must be positive"),
            ("LHSOBS 5\nDATASET:\nx TRIANGULAR 0 5 4", OpenGAMSError, "mode"),
            ("LHSOBS 5\nDATASET:\nx TRUNCATED NORMAL 1 1 0.5 1.5", OpenGAMSError, "between 0 and 1"),
            ("LHSOBS 5\nDATASET:\nx UNIFORM 1 a", OpenGAMSError, "'a' is not a number"),
            ("LHSOBS 5\nDATASET:\nx 1 SAME AS y", NotSupportedError, "SAME AS"),
            ("LHSOBS 5\nDATASET:\nx UNIFORM 0 1\nX UNIFORM 0 1", OpenGAMSError, "defined twice"),
            ("LHSOBS 5\nDATASET:\n", OpenGAMSError, "no variables"),
            ("LHSOBS 5\nLHSOPTS RANDOM SAMPLE\nLHSOPTS RANDOM PAIRING\nDATASET:\nx UNIFORM 0 1", OpenGAMSError, "given twice"),
            ("LHSOBS 5\nPRETRIN a.txt\nDATASET:\nx UNIFORM 0 1", NotSupportedError, "PRETRIN"),
            ("DATASET:\nx UNIFORM 0 1", OpenGAMSError, "LHSOBS"),
            ("LHSOBS 5\nDATASET:\na UNIFORM 0 1\nb UNIFORM 0 1\nc UNIFORM 0 1\nCORRELATE a b -.9\nCORRELATE a c -.9\n"
             "CORRELATE b c -.9", OpenGAMSError, "no variables can have"),
        ):
            with self.subTest(text=text), self.assertRaisesRegex(error, message):
                sample(parse_input(text), random.Random(1))

    def test_extreme_bounds_give_finite_numbers(self):
        big, tiny = 1.7e308, 5e-324
        for line, low, high in (
            ("x UNIFORM -1e308 1e308", -1e308, 1e308), (f"x UNIFORM {-big} {big}", -big, big),
            (f"x TRIANGULAR {-big} 0 {big}", -big, big), (f"x TRIANGULAR {-big} {big} {big}", -big, big),
            (f"x LOGUNIFORM {tiny} {big}", tiny, big), ("x LOGUNIFORM 1 1.0000000000000002", 1, 1.0000000000000002),
            (f"x BOUNDED NORMAL 0 1e308 {-big} {big}", -big, big), (f"x BOUNDED NORMAL {big} 1e300 {-big} {big}", -big, big),
            (f"x BOUNDED LOGNORMAL-N 700 100 1 {big}", 1, big), ("x TRUNCATED NORMAL 0 1e300 0 1", -1e302, 1e302),
        ):
            for pval in (1, 2):
                with self.subTest(line=line, pval=pval):
                    self.write("in.txt", f"LHSOBS 50\nLHSRSEED 1\nLHSPVAL {pval}\nLHSOUT x.gms\nDATASET:\n{line}")
                    run_lhs(str(self.dir / "in.txt"), str(self.dir))
                    values = [float(row.split()[-1]) for row in self.read("x.gms").splitlines() if row.startswith("  ") and " " in row.strip()]
                    self.assertEqual(len(values), 51)  # the point estimate and the draws
                    self.assertTrue(all(low <= value <= high for value in values), values)
        (self.dir / "x.gms").unlink()
        for line, message in (("x LOGUNIFORM 1 -1", "line 5: bounds: 1 is not below -1"), ("x LOGUNIFORM 0 1", "must be positive"),
                              ("x BOUNDED LOGNORMAL 1 2 1 -1", "not below"), ("x NORMAL 0 1e308", "x is too large"),
                              ("x EXPONENTIAL 1e-310", "x is too large"), ("x UNIFORM 0 1e999", "not a number")):
            with self.subTest(line=line), self.assertRaisesRegex(OpenGAMSError, message):
                self.write("in.txt", f"LHSOBS 50\nLHSRSEED 1\nLHSOUT x.gms\nDATASET:\n{line}")
                run_lhs(str(self.dir / "in.txt"), str(self.dir))
        self.assertFalse((self.dir / "x.gms").exists())

    LHS = """LHSTITL a test
LHSOBS 4
LHSSEED {seed}
lhspval 2
lhsopts RANDOM PAIRING
lhsout {out}
DATASET:
f1           1 Uniform                2.00         4.00
f2           1 Bounded normal         1.00         0.10         0.80         1.20
"""

    def test_lhs_exe_and_the_program_that_reads_its_output(self):
        """The Windows call sequence: lhs.exe writes GAMS source, and a nested GAMS run turns it into a GDX file."""
        self.write("lib/To_Gdx.gms", """$include %lhsout%
set d / d1*d%nDraws% /; parameter doe(d,var);
doe(d,var) = sum(obs$(obs.pos eq d.pos), LHSample("1",var,obs));
execute_unload "%gdxfile%" doe, pValue;
""")
        self.write("in.txt", self.LHS.format(seed="31.5", out="out\\lhsout.gms"))
        (self.dir / "out").mkdir()
        ctx = self.gams(r"""
Scalar level;
execute "lib\bin\lhs.exe in.txt > out/lhs.log"; level = errorLevel;
execute "%GAMSEXE% lib/to_gdx.gms --lhsout=out/lhsout.gms --nDraws=4 --gdxfile=out/lhs.gdx lo=2 o=out\sub.lst";
level = level + errorLevel;
Set known / d1*d4, f1, f2 /; Parameter draws(*,*), pv(*); execute_load "out/lhs.gdx" draws=doe, pv=pValue;
""")
        self.assertEqual(self.values(ctx, "level"), {})
        draws = self.values(ctx, "draws")
        self.assertEqual(len(draws), 8)
        self.assertEqual(sorted(int((draws[f"d{d}", "f1"] - 2) * 2) for d in range(1, 5)), [0, 1, 2, 3])
        self.assertAlmostEqual(self.values(ctx, "pv")[("f1",)], median(draws[f"d{d}", "f1"] for d in range(1, 5)))
        self.assertIn("4 observations of 2", self.read("out/lhs.log"))
        self.assertTrue((self.dir / "out/sub.lst").exists())
        first = self.read("out/lhsout.gms")
        self.gams('$call "lhs.exe in.txt"\n')
        self.assertEqual(self.read("out/lhsout.gms"), first)

    def test_lhs_exe_errors_leave_no_output(self):
        self.write("in.txt", self.LHS.format(seed=1, out="lhsout.gms").replace("Uniform", "Weibull"))
        for source in ('execute "lhs.exe in.txt";', '$call "lhs.exe in.txt"\n'):
            with self.subTest(source=source), self.assertRaisesRegex(NotSupportedError, "WEIBULL"):
                self.gams(source)
        self.write("in.txt", self.LHS.format(seed=1, out="lhs.dat"))
        with self.assertRaisesRegex(NotSupportedError, "only GAMS source"):
            self.gams('execute "lhs.exe in.txt";')
        self.write("in.txt", self.LHS.format(seed=1, out="lhsout.gms") + "x LOGNORMAL-N 1000 1\n")
        with self.assertRaisesRegex(OpenGAMSError, "too large"):
            self.gams('execute "lhs.exe in.txt";')
        with self.assertRaisesRegex(OpenGAMSError, "file not found: no.txt"):
            self.gams('execute "lhs.exe no.txt";')
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["in.txt"])


class Transfer(WorkDir):
    """gams.transfer inside embedded code."""

    def python(self, code, **options):
        body = "\n".join("  " + line for line in code.strip().split("\n"))
        return self.gams(f"embeddedCode Python:\n  from gams import transfer as gt\n{body}\nendEmbeddedCode\n", **options)

    def test_container_to_gdx(self):
        ctx = self.gams("""
Set i / i1*i3 /, known / d1*d3, f1, a, b, c /; Parameter doe(*,*), cost(i), total, m(*); Set d(*), arc(*,*);
embeddedCode Python:
  import gams.transfer as gt
  m = gt.Container()
  d = gt.Set(m, 'd', records=['d1', ('d2', 'second')], description='draws')
  gt.Parameter(m, 'p_doe', ['*', '*'], records=[('d%d' % (k + 1), 'f1', k / 4) for k in range(3)])
  gt.Parameter(m, 'cost', [d], records={'d1': 1, 'd2': 2.5})
  m.addParameter('total', records=7)
  m.addSet('arc', ['*', '*'], records=[('a', 'b'), ('b', 'c')])
  m.addAlias('dd', d)
  m['cost'].records = {'uni': ['d1', 'd2'], 'value': [float('inf'), 2.5]}
  assert 'COST' in m and m['cost'].number_records == 2 and m.listSymbols()[0] == 'd'
  m.write(r'%gams.scrdir%/lhs.gdx')
endEmbeddedCode
execute_load '%gams.scrdir%/lhs.gdx' doe=p_doe, m=cost, total, d, arc;
""")
        self.assertEqual(self.values(ctx, "doe"), {("d2", "f1"): 0.25, ("d3", "f1"): 0.5})
        self.assertEqual(self.values(ctx, "m"), {("d1",): math.inf, ("d2",): 2.5})
        self.assertEqual(self.values(ctx, "total"), {(): 7.0})
        self.assertEqual(ctx.sets["d"].element_descs.get(("d2",)), "second")
        self.assertEqual(ctx.sets["arc"].element_set, {("a", "b"), ("b", "c")})

    def test_read_change_write(self):
        write_gdx(self.dir / "in.gdx", [
            GdxSymbol("i", "set", 1, "items", ["*"], records={("a",): "", ("b",): "x"}),
            GdxSymbol("ip", "alias", 1, alias_of="i"),
            GdxSymbol("p", "par", 1, "", ["i"], records={("a",): 1.0, ("b",): EPS}),
            GdxSymbol("x", "var", 0, subtype="free", records={(): (1.0, 0.0, 0.0, 9.0, 1.0)})])
        self.python("""
m = gt.Container()
m.read('in.gdx', symbols=['i', 'ip', 'p'])
gt.Parameter(m, 'q', m['ip'], records=[('a', 3)])
m.write('out.gdx', eps_to_zero=False)
m.write('zero.gdx', symbols=['i', 'p'])
""")
        with GdxFile(self.dir / "out.gdx") as file:
            self.assertEqual(list(file.symbols), ["i", "ip", "p", "q"])
            self.assertEqual((file.symbols["p"].domain, file.symbols["q"].domain), (["i"], ["ip"]))
            self.assertTrue(is_eps(file.load("p").records[("b",)]))
        with GdxFile(self.dir / "zero.gdx") as file:
            self.assertFalse(is_eps(file.load("p").records[("b",)]))
        for code, error in (("gt.Container('in.gdx')", "x is a var"), ("gt.Container().read('in.gdx', 'zz')", "not in")):
            with self.subTest(code=code), self.assertRaisesRegex(OpenGAMSError, error):
                self.python(code)

    def test_errors(self):
        for code, message in (
            ("gt.Parameter(m, 'p', ['*'], records=[('a', 1), ('A', 2)])", "duplicate record"),
            ("gt.Parameter(m, 'p', ['*'], records=[('a', 'b', 1)])", "does not fit dimension 1"),
            ("gt.Parameter(m, 'p', ['*'], records=[('a', 'one')])", "is not a number"),
            ("gt.Set(m, 'S')", "already exists"),
            ("gt.Parameter(m, 'p', [m['s']], records=[('zz', 1)]); m.write('no.gdx')", "not in the domain set s"),
            ("gt.Set(m, 't', domain_forwarding=True)", "domain_forwarding"),
            ("m.addVariable('x')", "addVariable"), ("gt.Variable(m, 'x')", "Variable"),
            ("m.write(gt.Container())", "GDX file"),
            # sets of another container, with other elements under the same name
            ("i = gt.Container().addSet('s', records=['zz']); gt.Parameter(m, 'p', [i], records=[('zz', 1)])", "same container"),
            ("n = gt.Container(); i = gt.Alias(n, 's', gt.Set(n, 'z')); gt.Set(m, 't', i)", "same container"),
            ("gt.Alias(m, 'ss', gt.Container().addSet('s'))", "same container"),
            ("gt.Parameter(m, 'p', m['s'], records=[('a', 1)]); m.data.pop('s'); gt.Set(m, 's', records=['b']); "
             "m.write('no.gdx')", "same container"),
            # an alias changed after its use as a domain, and only its user is written
            *((f"j = m.addAlias('j', m['s']); k = m.addAlias('k', j); m.addParameter('p', j, records=[('zz', 1)]); {change}; "
               "m.write('no.gdx', symbols=['p'])", message) for change, message in (
                ("j.alias_with = gt.Container().addSet('s', records=['zz'])", "p: s is not a set or alias of the same"),
                ("k.alias_with = gt.Container().addSet('s', records=['zz']); j.alias_with = k", "p: s is not a set or alias of"),
                ("n = gt.Container(); j.alias_with = n.addAlias('k', n.addSet('s', records=['zz']))", "p: k is not a set or"),
                ("m.data['f'] = j.alias_with = gt.Container().addSet('f', records=['zz'])", "p: f is not a set or alias of"),
                ("j.alias_with = k; k.alias_with = j", "p: the alias j refers to itself"),
                ("j.alias_with = m.addSet('two', ['*', '*'], records=[('zz', 'a')])", "not one-dimensional"),
                ("j.alias_with = 's'", "'s' is not a Set or an Alias"))),
            ("gt.Alias(m, 'ss', gt.Parameter(m, 'p'))", "is not a Set or an Alias"),
        ):
            with self.subTest(code=code), self.assertRaisesRegex(OpenGAMSError, message):
                self.python(f"m = gt.Container()\ngt.Set(m, 's', records=['a'])\n{code}")
        self.assertFalse((self.dir / "no.gdx").exists())

    @unittest.skipUnless(has("pandas", "numpy"), "pandas not installed")
    def test_dataframes(self):
        ctx = self.gams("""
Set known / a, b, 1, 2 /; Parameter p(*,*);
embeddedCode Python:
  import numpy as np, pandas as pd
  from gams import transfer as gt
  frame = pd.DataFrame([('a', 1, np.float64(0.5)), ('b', 2, np.float64(1.5))], columns=['i', 'j', 'value'])
  m = gt.Container()
  p = gt.Parameter(m, 'p', ['*', '*'], records=frame)
  assert list(p.records.columns) == ['uni_0', 'uni_1', 'value'] and p.records['value'].sum() == 2
  c = gt.Set(m, 'c', records={'uni': np.array(['a', 'b'])})
  assert c.number_records == 2
  s = gt.Set(m, 's', records=pd.DataFrame({'x': ['a', 'b'], 'text': ['one', None]}))
  assert list(s.records.columns) == ['uni', 'element_text']
  m.write('p.gdx')
endEmbeddedCode
execute_load 'p.gdx' p;
""")
        self.assertEqual(self.values(ctx, "p"), {("a", "1"): 0.5, ("b", "2"): 1.5})

    @unittest.skipUnless(has("scipy", "numpy"), "SciPy not installed")
    def test_draws_with_scipy(self):
        """The Python replacement of lhs.exe: SciPy's sampler, the steering file of a put statement, a GDX file."""
        ctx = self.gams("""
$setglobal n 8
Set f / f1*f2 /, d / d1*d%n% /; Parameter lo(f) / f1 2, f2 0.5 /, up(f) / f1 4, f2 1.5 /, draws(*,*);
File steer / "%gams.scrdir%/lhsInput.txt" /; put steer;
put "LHSOBS %n%" / "DATASET: " /;
loop(f, put f.tl, " 1 ", "Uniform        ":15, lo(f), " ", up(f) /);
putclose;
EmbeddedCode Python:
from scipy.stats import qmc
from gams import transfer as gt
with open(r'%gams.scrdir%/lhsInput.txt') as handle:
    lines = [line for line in handle.read().split('DATASET:')[1].split(chr(10)) if line]
cube = qmc.LatinHypercube(d=len(lines), seed=5).random(n=%n%)
records = []
for k, line in enumerate(lines):
    low, high = float(line[30:42]), float(line[43:55])
    records += [('d%d' % (i + 1), 'f%d' % (k + 1), low + float(cube[i, k]) * (high - low)) for i in range(%n%)]
m = gt.Container()
gt.Parameter(m, 'p_doe', ['*', '*'], records=records)
m.write(r'%gams.scrdir%' + '/lhs.gdx')
EndEmbeddedCode
execute_load "%gams.scrdir%/lhs.gdx" draws=p_doe;
""")
        draws = self.values(ctx, "draws")
        for factor, low in (("f1", 2.0), ("f2", 0.5)):
            width = {"f1": 2.0, "f2": 1.0}[factor]
            self.assertEqual(sorted(int((draws[f"d{d}", factor] - low) / width * 8) for d in range(1, 9)), list(range(8)))


class ChildRuns(WorkDir):
    CHILD = """Parameter p(i); p(i) = i.pos;
"""

    def test_sensitivity_analysis(self):
        """A program that draws factors, runs a model for each draw in the background and merges the results."""
        self.write("model.gms", """
Set i / a, b /; Parameter p(i) / a 10, b 20 /, res(*,i);
$include "settings_%iScen%.inc"
$ifi "%iScen%"=="d3" abort "no solution for %pgmName%";
res("%iScen%",i) = p(i) * %factor%;
execute_unload "res_%iScen%.gdx" res;
""")
        source = r"""
Set d / d1*d4 /, i / a, b /, started(d), busy(d), failed(d); Parameter job(d), draw(d), res(*,i); Scalar rc;
draw(d) = d.pos / 2;
Set draws(d,i); draws(d,i) = yes;
File scen / %gams.scrdir%\scen.inc /, batch; scen.nd = 10; scen.lw = 0; batch.lw = 0;
loop(d,
  put scen;
  loop(draws(d,i), put " p('", i.tl, "') = ", draw(d), " * p('", i.tl, "');" /);
  putclose;
  put_utility batch 'shell' / "type %gams.scrdir%\scen.inc > .\settings_",d.tl,".inc";
  put_utility 'exec.async' / '%GAMSEXE% ./model.gms' ' --iScen='d.tl:0' -maxProcDir=255 -output='d.tl:0'.lst',
                             ' lo=3 --pgmName="'d.tl:0' (',d.pos:0:0,' of ',card(d):0:0,')" --factor=3';
  started(d) = yes;  job(d) = JobHandle;
  busy(started) = yes$(jobStatus(job(started)) eq 1);
  while(card(busy) ge 2, rc = sleep(0.05); busy(started) = yes$(jobStatus(job(started)) eq 1));
);
while(card(busy), rc = sleep(0.05); busy(started) = yes$(jobStatus(job(started)) eq 1));
loop(d,
  execError = 0;
  put_utility 'gdxin' / 'res_',d.tl:0,'.gdx';
  execute_loadpoint res;
  failed(d) = yes$execError;
);
execError = 0;
"""
        ctx = self.gams(source)
        self.assertEqual(self.values(ctx, "res"),
                         {(f"d{n}", i): n / 2 * 3 * p for n in (1, 2, 4) for i, p in (("a", 10), ("b", 20))})
        self.assertEqual(ctx.sets["failed"].elements, [("d3",)])
        self.assertIn("no solution for d3 (3 of 4)", self.read("d3.lst"))
        with self.assertRaisesRegex(EvaluationError, "1 execution error"):  # not cleared: the run must not end well
            self.gams("Parameter p; put_utility 'gdxin' / 'none.gdx'; execute_load p;")

    def test_gams_command_line(self):
        self.write("sub dir/m.gms", "")

        def find(name):
            path = self.dir / name.replace("\\", "/")
            return str(path) if path.is_file() else None

        command = r'"C:\GAMS\50\gams.exe" "sub dir\m" --a="x y" --b= -optdir=opt u1=z lo=2 wdir=sub'
        arguments = _gams_command(command, str(self.dir), find)
        self.assertEqual(arguments[4:], [
            str(self.dir / "sub dir/m.gms"), "--allow-exec", f"--lst={self.dir}/sub/m.lst", f"--gams-arg=curdir={self.dir}/sub",
            "--gams-arg=--a=x y", "--gams-arg=--b=", "--gams-arg=optdir=opt", "--gams-arg=user1=z"])
        for tail, error, message in (("gdx=out", NotSupportedError, "option gdx"), ("--x", OpenGAMSError, "name=value"),
                                     ("nlp=conopt", NotSupportedError, "option nlp")):
            with self.subTest(tail=tail), self.assertRaisesRegex(error, message):
                _gams_command(f"gams 'sub dir/m.gms' {tail}", str(self.dir), find)
        with self.assertRaisesRegex(OpenGAMSError, "file not found: none.gms"):
            self.gams('execute "%gamsexe% none.gms";')

    def test_nested_run_reports_its_error(self):
        self.write("bad.gms", "Scalar a; a = 1 / 0;")
        ctx = self.gams("Scalar e; execute '%gamsexe% bad.gms'; e = errorLevel;")
        self.assertEqual(self.values(ctx, "e"), {(): 2.0})
        self.assertIn("Division by zero", self.read("bad.lst"))
        self.gams("Scalar s; execute '%gamsexe% bad.gms > run.log'; execute.async 'gams bad.gms > back.log';\n"
                  "while(jobStatus(jobHandle) eq 1, s = sleep(0.02));")
        self.assertIn("Division by zero", self.read("run.log"))
        self.assertIn("Division by zero", self.read("back.log"))
        with self.assertRaisesRegex(OpenGAMSError, "return code 2"):
            self.gams("$call.checkErrorLevel gams bad.gms\n")

    def test_nested_run_does_not_import_from_the_model_folder(self):
        self.write("json.py", "raise SystemExit('planted')")
        self.write("m.gms", "Scalar a / 1 /; execute_unload 'm.gdx' a;")
        self.gams("execute.checkErrorLevel 'gams m.gms';")
        self.assertTrue((self.dir / "m.gdx").exists())

    def test_jobs(self):
        ctx = self.gams("""
Scalar h, s0, s1, s2, e, k, w, none;
none = jobStatus(99999999);
put_utility 'exec.async' / 'sleep 30'; h = jobHandle; s1 = jobStatus(h); k = jobKill(h);
execute.async 'exit 3'; h = jobHandle;
w = sleep(0.01); while(jobStatus(h) eq 1, w = sleep(0.01)); s2 = jobStatus(h); e = errorLevel;
""")
        self.assertEqual({n: self.values(ctx, n)[()] for n in ("none", "s1", "k", "s2", "e", "w")},
                         {"none": 3, "s1": 1, "k": 1, "s2": 2, "e": 3, "w": 0.01})
        for command in ("gdxxrw a.gdx", "lhs.exe a.txt", "type a.txt > b.txt"):
            with self.subTest(command=command), self.assertRaisesRegex(NotSupportedError, "in the background"):
                start_command(command, str(self.dir), {}, lambda name: None)

    def test_without_permission(self):
        self.write("m.gms", "")
        for source in ("execute 'lhs.exe a.txt';", "execute.async 'gams m.gms';", "put_utility 'exec.async' / 'gams m.gms';",
                       "$call gams m.gms\n", "$call lhs.exe a.txt\n", "embeddedCode Connect:\nendEmbeddedCode\n",
                       "$onEmbeddedCode Connect:\n- GAMSWriter:\n$offEmbeddedCode\n",
                       "embeddedCode Python:\nfrom gams import transfer\nendEmbeddedCode\n"):
            with self.subTest(source=source):
                with self.assertRaisesRegex(OpenGAMSError, "--allow-exec"):
                    self.gams(source, allow_exec=False)
                reply = handle_run_request({"source": source, "allow_exec": True})
                self.assertIn("--allow-exec", str(reply))
        self.assertEqual(preprocess_gams("* c\n%gamsexe%").text, "\n%gamsexe%")


class Statements(WorkDir):
    def test_loadpoint(self):
        self.gams("""Set i / a, b, c /; Variable x(i); Equation e(i); e(i).. x(i) =g= 0; Parameter p(i) / b 2 /, q / 5 /;
x.l(i) = 5; x.m(i) = 3; x.up('a') = 1; x.l('a') = 0; x.m('b') = 0; e.l('a') = 4; execute_unload 'x.gdx';""")
        head = """Set i / a, b, c /; Variable x(i), new(i); Equation e(i); e(i).. x(i) =g= 0; Parameter p(i), q;
x.l(i) = 7; x.up(i) = 20; x.m(i) = 8; e.l(i) = 9; p(i) = 10; q = 1; new.l(i) = 6;\n"""
        levels = {("b",): 5.0, ("c",): 5.0}
        for load, p in (("execute_loadpoint 'x.gdx';", 10.0), ("execute_loadpoint 'x.gdx' x, e, p;", 2.0),
                        ("put_utility 'gdxin' / 'x.gdx'; execute_loadpoint p, e; execute_loadpoint x;", 2.0)):
            with self.subTest(load=load):
                ctx = self.gams(head + load)
                x = ctx.vars["x"]
                self.assertEqual({k: v for k, v in x.level.items() if v}, levels)
                self.assertEqual({k: v for k, v in x.marginal.items() if v}, {("a",): 3.0, ("c",): 3.0})
                self.assertEqual(set(x.upper.values()), {20.0})  # bounds are not part of a point
                self.assertEqual(ctx.eqs["e"].level["a",], 4.0)
                self.assertEqual((self.values(ctx, "p")["b",], self.values(ctx, "p")["a",]), (p, 10.0))
                self.assertEqual((self.values(ctx, "q")[()], ctx.vars["new"].level["a",]), (1.0, 6.0))
        for source in ("execute_load p;", "execute_loadpoint;", "execute_unload;"):
            with self.subTest(source=source), self.assertRaisesRegex(EvaluationError, "needs put_utility"):
                self.gams("Parameter p;\n" + source)
        self.gams("Parameter p; put_utility 'gdxin' / 'x.gdx'; execute_load p;", check_only=True)
        ctx = self.gams("Scalar s / 4 /, t; put_utility 'gdxout' / 'o.gdx'; execute_unload s; execute_load 'o.gdx' t=s;")
        self.assertEqual(self.values(ctx, "t"), {(): 4.0})

    def test_put_drops_blanks_at_the_end_of_a_line(self):
        self.gams("""File a / a.txt /, b / b.txt /; b.pc = 7; b.pw = 6;
put a "DATASET: " / "x":5 / ' y ' / "  " / "z" /; putclose; put b "x " /; putclose;""")
        self.assertEqual(self.read("a.txt"), "DATASET:\nx\n y\n\nz\n")
        self.assertEqual(self.read("b.txt"), "x     \n")

    def test_windows_file_name_without_quotes(self):
        (self.dir / "sub").mkdir()
        self.gams("File f / ./sub\\a.txt /, g / b.txt /; put f 'x' /; putclose; put g 'y' /; putclose;")
        self.assertEqual((self.read("sub/a.txt"), self.read("b.txt")), ("x\n", "y\n"))
        with self.assertRaises(ParseError):
            parse_gams("Scalar a; a = 1 \\ 2;")

    def test_function_library(self):
        ctx = self.gams("""
$funclibin sto stodclib
Functions pdfNormal / sto.pdfnormal /
          prob "probability" / sto.cdfNormal /, inv / sto.icdfNormal /;
Scalar a, b, c; a = pdfNormal(1, 1, 0.1); b = prob(1.2, 1, 0.1); c = inv(b, 1, 0.1);
""")
        n = NormalDist(1, 0.1)
        self.gams("Set i / a /, function / b /;\nParameters p(i)\n  functions(i) / a 1 /;\nfunctions(i) = 2;")
        for name, expected in (("a", n.pdf(1)), ("b", n.cdf(1.2)), ("c", 1.2)):
            self.assertAlmostEqual(self.values(ctx, name)[()], expected, places=12)
        for source, error, message in (
            ("$funclibin tri tricclib\n", NotSupportedError, "tricclib"),
            ("$funclibin s stodclib\nFunction f / s.pdfGamma /;", NotSupportedError, "pdfGamma"),
            ("Function f / s.pdfNormal /;", ParseError, r"\$funcLibIn"),
            ("Scalar a; a = pdfNormal(1,1,1);", OpenGAMSError, "(?i)pdfnormal"),
            ("$funclibin s stodclib\nFunction f / s.pdfNormal /; Scalar a; a = f(1, 1, -1);", EvaluationError, "pdfnormal"),
        ):
            with self.subTest(source=source), self.assertRaisesRegex(error, message):
                self.gams(source)


# ---------------------------------------------------------------------------
# 3. Excel shock files through GAMS Connect
# ---------------------------------------------------------------------------


class Yaml(unittest.TestCase):
    def test_instructions(self):
        parsed = parse_yaml(r"""
# comment
- PandasExcelReader:
    file:  'C:\my dir/#1.xlsx'   # trailing
    symbols:
      - name: input
        rowDimension: 7
        range: Sector shares!A1
      - {name: check, type: set}
      -
        name: "a\tb"
        valueSubstitutions: { .nan: '', 0: eps, "x, y": -1.5, -inf: .inf }
- GAMSWriter:
    symbols:
    - name: it's
    writeAll: True
""")
        reader, writer = parsed[0]["PandasExcelReader"], parsed[1]["GAMSWriter"]
        self.assertEqual(reader["file"], r"C:\my dir/#1.xlsx")
        self.assertEqual(reader["symbols"][:2], [{"name": "input", "rowDimension": 7, "range": "Sector shares!A1"},
                                                 {"name": "check", "type": "set"}])
        blank, *others = reader["symbols"][2]["valueSubstitutions"].items()
        self.assertTrue(math.isnan(blank[0]) and blank[1] == "")
        self.assertEqual(others, [(0, "eps"), ("x, y", -1.5), ("-inf", math.inf)])
        self.assertEqual(writer, {"symbols": [{"name": "it's"}], "writeAll": True})
        self.assertIsNone(parse_yaml("\n # nothing\n"))

    def test_scalars(self):
        for text, value in (("7", 7), ("-1", -1), ("007", "007"), ("1e3", "1e3"), ("1.5e-3", 0.0015), ("no", False),
                            ("~", None), ("''", ""), ("a#b", "a#b"), (r'"foo\" # not a comment" # one', 'foo" # not a comment'),
                            ("'it''s # text' # one", "it's # text"), ("it's # one", "it's"), ("x 'y # one'", "x 'y"),
                            ("[1, 'a # b', ] # one", [1, "a # b"]), ("[~, '']", [None, ""]), (r'"\\" # one', "\\"), ("http://x", "http://x"), ("'x: y'", "x: y")):
            with self.subTest(text=text):
                self.assertEqual(parse_yaml(f"k: {text}")["k"], value)

    def test_refused(self):
        for text, line in (("a: 1\na: 2", 2), ("a: &x 1", 1), ("a: *x", 1), ("a: !t 1", 1), ("a: |2\n  x", 1), ("a: >\n  x", 1), ("a: b: c", 1),
                           ("\ta: 1", 1), ("a:\n  - 1\n   - 2", 3), ("a: 'x", 1), ("a: [1, 2", 1), ("a: {b}", 1), ("---\na: 1", 1),
                           ("a: {[a]: 2}", 1), ("a: {{b: 1}: 2}", 1), ("a: [1,,2]", 1), ("a: [,1]", 1), ("a: {b: 1,,c: 2}", 1),
                           ("a: 1\n  b: 2", 2), ("a: 1\nb", 2), ('a: "\\q"', 1), ("a: {b: 1, b: 2}", 1), ("a: x\n  y", 2)):
            with self.subTest(text=text), self.assertRaises(OpenGAMSError) as caught:
                parse_yaml(text)
            self.assertEqual(caught.exception.embedded_line, line, text)


class ConnectWithoutExcel(WorkDir):
    def test_refused_agents_and_options(self):
        head = "Set i / a /; Parameter p(i);\n$onEmbeddedCode Connect:\n"
        for body, error, message in (
            ("- SQLReader:\n    file: a.csv", NotSupportedError, "agent SQLReader"),
            ("- DomainWriter:\n    code: x", NotSupportedError, "agent DomainWriter"),
            ("- PandasExcelReader:\n    file: a.xlsx\n    symbols: []\n    sheets: 1", NotSupportedError, "option sheets"),
            ("- PandasExcelReader:\n    symbols: []", LexError, "option file is required"),
            ("- PandasExcelReader:\n    file: a.xlsx\n    symbols:\n      - name: p", LexError, "file not found: a.xlsx"),
            ("- GAMSWriter:\n    mergeType: add", LexError, "mergeType must be one of"),
            ("- GAMSWriter:\n    duplicateRecords: none", LexError, "duplicateRecords"),
            ("- GAMSWriter:\n    symbols:\n      - name: q", LexError, "q is not in the Connect database"),
            ("- GAMSReader:\n    symbols:\n      - name: q", LexError, "q is not a symbol"),
            ("- GAMSWriter: {writeAll: true, symbols: [{name: typo, unsupported: 42}]}", NotSupportedError, "option unsupported"),
            ("- GAMSWriter: {writeAll: true, symbols: [{name: p}]}", LexError, "either writeAll"),
            ("- GAMSWriter: {symbols: []}", LexError, "either writeAll"),
            ("- GAMSWriter: {writeAll: false}", LexError, "symbols is missing"),
            ("- PandasExcelReader: {file: a.xlsx, symbols: [], type: scalar}", LexError, "type must be one of"),
            ("- PandasExcelReader: {file: a.xlsx, rowDimension: x, symbols: [{name: p, rowDimension: 1}]}", LexError, "for rowDimension"),
            ("GAMSWriter:\n  writeAll: True", LexError, "must be a list"),
            ("- a: 1\n  a: 2", LexError, "given twice"),
        ):
            with self.subTest(body=body), self.assertRaisesRegex(error, message) as caught:
                self.gams(head + body + "\n$offEmbeddedCode\n", filename="m.gms")
            self.assertEqual(caught.exception.file, "m.gms")
        self.assertEqual(caught.exception.line, 4)  # the line of the YAML error, not of the block

    def test_symbols_through_the_connect_database(self):
        ctx = self.gams("""
Set i / a, b /; Parameter p(i) / a 1, b eps /, q(i), r(i) / b 9 /;
$onEmbeddedCode Connect:
- GAMSReader:
    symbols:
      - name: p
        newName: copy
- GAMSWriter:
    symbols:
      - {name: copy, newName: q}
$offEmbeddedCode q
p(i) = 5;
embeddedCode Connect:
- GAMSReader:
    symbols: [{name: p}]
- GAMSWriter:
    symbols: [{name: p, newName: r}]
    mergeType: replace
endEmbeddedCode r
""")
        self.assertEqual(self.values(ctx, "q"), {("a",): 1.0, ("b",): EPS})
        self.assertEqual(self.values(ctx, "r"), {("a",): 5.0, ("b",): 5.0})
        with self.assertRaisesRegex(LexError, "no GAMSWriter wrote it"):
            self.gams("Set i / a /;\n$onEmbeddedCode Connect:\n$offEmbeddedCode i\n")
        with self.assertRaisesRegex(NotSupportedError, "written earlier"):
            symbol = GdxSymbol("p", "par", 0, records={(): 1.0})
            run_block("- GAMSReader: {symbols: [{name: p}]}\n- GAMSWriter:\n- GAMSReader: {symbols: [{name: p, newName: q}]}",
                      types.SimpleNamespace(symbol=lambda name, records: symbol, names=list), str(self.dir))

    def test_writer_stores_all_or_nothing(self):
        read = "- GAMSReader: {symbols: [{name: p}]}\n"
        head = "Set i / a /, s(i), j / b /; Parameter p(i), q(i), two(i,i), other(j); q(i) = 1; p('a') = 7;\n"
        for second, message in (("missing", "missing is not declared"), ("s", "'s' is a set"), ("two", "has 2 dimension"),
                                ("other, domainCheckType: checked", "Domain violation")):
            writer = f"- GAMSWriter:\n    symbols: [{{name: p, newName: q}}, {{name: p, newName: {second}}}]\n"
            python = ("from gams.connect import ConnectDatabase\ncdb = ConnectDatabase('', ecdb=gams)\n"
                      "cdb.execute({'GAMSReader': {'symbols': [{'name': 'p'}]}})\ntry:\n  cdb.execute({'GAMSWriter': "
                      f"{{'symbols': [{{'name': 'p', 'newName': 'q'}}, {{'name': 'p', 'newName': '{second}'}}]}}}})\n"
                      "except Exception as error:\n  print(error)\n")
            with self.subTest(second=second):
                runtime = GAMSRuntime(base_dir=str(self.dir), allow_exec=True)
                with self.assertRaisesRegex(EvaluationError, message):
                    runtime.run_source(head + f"embeddedCode Connect:\n{read}{writer}endEmbeddedCode\n")
                self.assertEqual(self.values(runtime.ctx, "q"), {("a",): 1.0})
                with self.assertRaisesRegex(LexError, message):
                    self.gams(head.replace("p(i),", "p(i) / a 7 /,") + f"$onEmbeddedCode Connect:\n{read}{writer}$offEmbeddedCode\n")
                if "," not in second:  # caught in Python, so the program goes on: q has not been written
                    with self.assertRaisesRegex(EvaluationError, "never stored it"):
                        self.gams(head + f"embeddedCode Python:\n{python}endEmbeddedCode q\n")

    def test_writers_in_python_add_up(self):
        ctx = self.gams("""
Set i / a, b /; Parameter p(i) / a 1 /, r(i) / b 2 /, sum1(i), last(i), again(i);
embeddedCode Python:
from gams.connect import ConnectDatabase
for name in ('p', 'r'):
    cdb = ConnectDatabase(gams._system_directory, gams)
    cdb.execute({'GAMSReader': {'symbols': [{'name': name}]}})
    cdb.execute({'GAMSWriter': {'mergeType': 'merge', 'symbols': [{'name': name, 'newName': 'sum1'}]}})
    cdb.execute({'GAMSWriter': {'mergeType': 'replace', 'symbols': [{'name': name, 'newName': 'last'}]}})
    gams.set('again', gams.db[name])
endEmbeddedCode sum1 last again
""")
        self.assertEqual(self.values(ctx, "sum1"), {("a",): 1.0, ("b",): 2.0})
        self.assertEqual((self.values(ctx, "last"), self.values(ctx, "again")), ({("b",): 2.0}, {("a",): 1.0, ("b",): 2.0}))

    def test_replaced_records_stay_replaced(self):
        head = "Set i / a, b, c /, one(i) / a /; Parameter p(i) / a 1 /, r(i) / b 2 /, q(i) / c 3 /, v(one);\n"
        a, b, c = {("a",): 1.0}, {("b",): 2.0}, {("c",): 3.0}
        python = ("from gams.connect import ConnectDatabase\nfor name, mode in [('p', '{}'), ('r', '{}')]:\n"
                  "    db = ConnectDatabase('', gams)\n    db.execute({{'GAMSReader': {{'symbols': [{{'name': name}}]}}}})\n"
                  "    db.execute({{'GAMSWriter': {{'mergeType': mode, 'symbols': [{{'name': name, 'newName': 'q'}}]}}}})\n")
        calls = "gams.set('q', gams.db['p'], mergeType='{}')\ngams.set('q', gams.db['r'], mergeType='{}')\n"
        connect = ("- GAMSReader: {{symbols: [{{name: p}}, {{name: r}}]}}\n- GAMSWriter:\n    symbols:\n"
                   "      - {{name: p, newName: q, mergeType: {}}}\n      - {{name: r, newName: q, mergeType: {}}}\n")
        for modes, expected in ((("replace", "merge"), {**a, **b}), (("merge", "replace"), b),
                                (("replace", "replace"), b), (("merge", "merge"), {**a, **b, **c})):
            for language, code in (("Python", python), ("Python", calls), ("Connect", connect)):
                block = f"{language}:\n{code.format(*modes)}"
                for source in (f"embeddedCode {block}endEmbeddedCode q\n", f"$onEmbeddedCode {block}$offEmbeddedCode q\n"):
                    with self.subTest(modes=modes, source=source):
                        self.assertEqual(self.values(self.gams(head + source), "q"), expected)
        for modes, expected in ((("default", "merge"), {**a, **b}), (("merge", "default"), b), (("default", "default"), b)):
            for language, code in (("Python", python), ("Connect", connect)):
                with self.subTest(modes=modes, language=language):
                    ctx = self.gams(f"{head}$onMultiR\n$onEmbeddedCode {language}:\n{code.format(*modes)}$offEmbeddedCode q\n")
                    self.assertEqual(self.values(ctx, "q"), expected)

    def test_each_write_has_its_own_domain_check(self):
        head = "Set i / a, b /, one(i) / a /; Parameter bad(i) / b 1 /, good(i) / a 2 /, v(one), after;\n"
        calls = "gams.set('v', gams.db['bad']{})\ngams.set('v', gams.db['good'], mergeType='merge'{})\n"
        connect = "- GAMSReader: {{symbols: [{{name: bad}}, {{name: good}}]}}\n- GAMSWriter:\n    symbols:\n" \
                  "      - {{name: bad, newName: v{}}}\n      - {{name: good, newName: v, mergeType: merge{}}}\n"
        python = ("from gams.connect import ConnectDatabase\nfor item in [dict(name='bad'{}), dict(name='good'{})]:\n"
                  "    db = ConnectDatabase('', gams)\n    db.execute({{'GAMSReader': {{'symbols': [{{'name': item['name']}}]}}}})\n"
                  "    db.execute({{'GAMSWriter': {{'symbols': [{{'newName': 'v', 'mergeType': 'merge', **item}}]}}}})\n")
        compiled, run = "$onEmbeddedCode {}$offEmbeddedCode v\n", "embeddedCode {}endEmbeddedCode v\n"
        for block, first, second, fails in (
            ("$offFiltered\n" + compiled, None, "filtered", True), ("$offFiltered\n" + compiled, "filtered", None, False),
            ("$onFiltered\n" + compiled, None, "checked", False), ("$onFiltered\n" + compiled, "checked", None, True),
            (compiled, "checked", "filtered", True), (compiled, "filtered", "checked", False),
            (run, None, "checked", False), (run, "checked", None, True),  # at run time the default is filtered
            (run, "checked", "filtered", True), (run, "filtered", "checked", False),
        ):
            for language, code, option in (("Python", calls, ", domCheck='{}'"), ("Python", python, ", domainCheckType='{}'"),
                                           ("Connect", connect, ", domainCheckType: {}")):
                text = code.format(*(option.format(check) if check else "" for check in (first, second)))
                source = head + block.format(f"{language}:\n{text}")
                with self.subTest(source=source):
                    if fails:
                        with self.assertRaisesRegex(OpenGAMSError, "Domain violation"):
                            self.gams(source)
                    else:
                        self.assertEqual(self.values(self.gams(source), "v"), {("a",): 2.0})

    def test_a_later_write_wins(self):
        code = ("gams.set('q', [('a', 1.0), ('b', 2.0)], mergeType='{0}')\ngams.set('q', [('A', 0.0), ('c', 5.0)], mergeType='merge')\n"
                "gams.set('t', [('a', 'old')], mergeType='{0}')\ngams.set('t', [('a', 'new'), 'b'], mergeType='merge')\n")
        for mode in ("replace", "merge"):
            for block in ("$onEmbeddedCode Python:\n{}$offEmbeddedCode q t\n", "embeddedCode Python:\n{}endEmbeddedCode q t\n"):
                with self.subTest(mode=mode, block=block):
                    ctx = self.gams("Set i / a, b, c /, t(i); Parameter q(i);\n" + block.format(code.format(mode)))
                    self.assertEqual({k: v for k, v in self.values(ctx, "q").items() if v}, {("b",): 2.0, ("c",): 5.0})
                    self.assertEqual((ctx.sets["t"].element_set, ctx.sets["t"].element_descs.get(("a",))), ({("a",), ("b",)}, "new"))
        # a record of a variable is replaced as a whole, also by values that are the defaults
        first, second = (f"gams.set('x', [('a', {record}, 1.0)], mergeType='{{}}')\n" for record in
                         ("5.0, 2.0, 1.0, 7.0", "0.0, 0.0, 0.0, float('inf')"))
        for code in (f"embeddedCode Python:\n{first}{second}endEmbeddedCode x\n",
                     f"$onEmbeddedCode Python:\n{first}{second}$offEmbeddedCode x\n",
                     f"$onEmbeddedCode Python:\n{first}$offEmbeddedCode x\nembeddedCode Python:\n{second}endEmbeddedCode x\n"):
            with self.subTest(code=code):
                x = self.gams("Set i / a, b /; Positive Variable x(i);\n" + code.format("replace", "merge")).vars["x"]
                self.assertEqual((x.level, x.marginal, x.lower, x.upper), ({}, {}, {}, {}))

    def test_merge_into_data_kept_as_one_default(self):
        # a constant assigned to 100,000 tuples or more is stored once, as the default of all of them
        head = ("Set i / i1*i1000 /, j / j1*j100 /; Positive Variable x(i,j), y(i,j); Equation e(i,j), f(i,j);\n"
                "e(i,j).. x(i,j) =g= 0; f(i,j).. x(i,j) =g= 0;\nx.up(i,j) = 7;\n"
                "{0}.l(i,j) = 5; {0}.m(i,j) = 6; {0}.scale(i,j) = 8;\n{1}.m('i1','j1') = 2;\n")
        python = ("embeddedCode Python:\ngams.set('{0}', [('i1', 'j1', 0., 2., 0., float('inf'), 1.)], mergeType='merge')\n"
                  "endEmbeddedCode {0}\n")
        connect = ("embeddedCode Connect:\n- GAMSReader: {{symbols: [{{name: {1}}}]}}\n"
                   "- GAMSWriter: {{symbols: [{{name: {1}, newName: {0}, mergeType: merge}}]}}\nendEmbeddedCode {0}\n")
        for name, other in (("x", "y"), ("e", "f")):
            for block in (python, connect):
                with self.subTest(name=name, block=block):
                    ctx = self.gams((head + block + "Parameter r(*);\nr('l') = {0}.l('i1','j1'); r('m') = {0}.m('i1','j1');\n"
                                     "r('scale') = {0}.scale('i1','j1'); r('other') = {0}.l('i1','j2');\n").format(name, other))
                    symbol = ctx.vars.get(name) or ctx.eqs[name]
                    self.assertTrue(symbol.level.blanket and symbol.marginal.blanket and symbol.scale.blanket)
                    self.assertEqual(self.values(ctx, "r"), {("m",): 2.0, ("scale",): 1.0, ("other",): 5.0})
                    self.assertEqual((symbol.lower[("i1", "j1")], symbol.upper[("i1", "j1")]), (0.0, math.inf))

    def test_equation_data_kept_as_one_default_is_exported(self):
        with mock.patch.object(evaluator, "BLANKET_SIZE", 1):
            for export in (lambda ctx: [r["level"] for r in context_to_ogdx_dict(ctx)["equations"]["e"]["records"]],
                           lambda ctx: [float(line.split(",")[1]) for line in export_symbol_csv(ctx, "e").split()[1:]]):
                ctx = self.gams("Set i / a, b /; Variable x(i); Equation e(i); e(i).. x(i) =g= 0;\ne.l(i) = 9;\n")
                self.assertEqual(ctx.eqs["e"].level.blanket, not RUST)
                self.assertEqual(export(ctx), [9.0, 9.0])

    def test_later_blocks_see_the_changed_environment(self):
        block = "embeddedCode Python:\nimport os\n{}\nendEmbeddedCode {}\n"
        ctx = self.gams("$setEnv OG_PROBE before\nSet i / a /; Parameter v(i), w(i);\n"
                        + block.format("gams.set('v', [('a', len(os.environ['OG_PROBE']))])\nos.environ['OG_PROBE'] = 'x'", "v")
                        + block.format("gams.set('w', [('a', len(os.environ['OG_PROBE']))])", "w"), allow_exec=True)
        self.assertEqual((self.values(ctx, "v"), self.values(ctx, "w")), ({("a",): 6.0}, {("a",): 1.0}))
        self.assertNotIn("OG_PROBE", os.environ)

    def test_environment_changes_only_if_the_block_succeeds(self):
        for output, message in (("gams.set('v', [('b', 1.0)], domCheck='checked')", "Domain violation"), ("pass", "never stored it"),
                                ("gams.set('v', [('a', 1.0)])", None)):
            code = f"import os\nos.environ['OG_PROBE'] = 'changed'\nos.environ.pop('OG_OLD')\n{output}\n"
            head = "Set i / a, b /, one(i) / a /; Parameter v(one);\n"
            before, after = {"OG_PROBE": "before", "OG_OLD": "x"}, {"OG_PROBE": "changed", "OG_OLD": None}
            pre = Preprocessor(str(self.dir), allow_exec=True, env=before)
            runtime = GAMSRuntime(base_dir=str(self.dir), allow_exec=True)
            set_env = "$setEnv OG_PROBE before\n$setEnv OG_OLD x\n"
            # The Rust engine shows its environment only to later blocks, see test_later_blocks_see_the_changed_environment
            for run, env in ((lambda: pre.run(f"{head}$onEmbeddedCode Python:\n{code}$offEmbeddedCode v\n"), lambda: pre.env),
                             (lambda: runtime.run_source(f"{set_env}{head}embeddedCode Python:\n{code}endEmbeddedCode v\n"),
                              None if RUST else lambda: runtime._env)):
                with self.subTest(output=output):
                    if message:
                        with self.assertRaisesRegex(OpenGAMSError, message):
                            run()
                    else:
                        run()
                    if env:
                        self.assertEqual({name: env().get(name) for name in before}, before if message else after)

    def test_dry_run_knows_what_is_unknown(self):
        pre = preprocess_gams(
            "Set i / a /, s(*);\n$onEmbeddedCode Connect:\n- PandasExcelReader:\n    file: none.xlsx\n    symbols:\n"
            "      - name: s\n$offEmbeddedCode\n$ife card(s)>0 $abort no\n", str(self.dir), allow_exec=True, dry_run=True)
        self.assertEqual([a.done for a in pre.actions], [False])
        self.assertIn("card(s) is not known", pre.assumptions[0][1])

    def test_generated_include_file(self):
        """Python runs before the $include below it, with the keys of a set in the requested format."""
        ctx = self.gams("""
Set blocks / "Macro", "Sector shares" /, pair(*,*) / a.b /; Set seen(*); Parameter n(*);
$onEmbeddedCode Python:
  assert list(gams.get('pair', keyFormat=KeyFormat.TUPLE)) == [('a', 'b')]
  assert list(gams.get('pair', keyFormat=KeyFormat.FLAT)) == [('a', 'b')]
  assert list(gams.get('n', keyFormat=KeyFormat.SKIP)) == []
  with open(r'%gams.scrdir%/sheets.inc', 'w') as f:
      for block in list(gams.get('blocks', keyFormat=KeyFormat.FLAT)):
          f.write('$setglobal cur "' + str(block) + '"\\n')
          f.write('$include one.inc\\n')
  f.closed
$offEmbeddedCode
$onmulti
$include '%gams.scrdir%/sheets.inc'
$offmulti
""" if self.write("one.inc", 'set seen / "%cur%" /;\n') is None else "")
        self.assertEqual(ctx.sets["seen"].element_set, {("macro",), ("sector shares",)})


@unittest.skipUnless(HAS_OPENPYXL, "openpyxl not installed")
class ExcelShocks(WorkDir):
    HEAD = """
$onglobal
Set t / 2020*2022 /, r / n, s /, blocks / Macro, "Sector shares" /, state / endo, exo /;
Singleton Set t0(t) / 2020 /; Set ts(t); ts(t) = yes;
Variables gdp(t), tfp(t) "productivity", shr(r,t), chi(r,t);
Set vars / gdp, tfp, shr, chi /;
$onmulti
Set vars / exo /;
$offmulti
Parameter input(blocks,*,state,*,*,*,*,t) "values"; Set check(*,*,*,*,*,*);
"""
    SHEETS = HEAD + """
$onEmbeddedCode Python:
  with open('sheets.inc', 'w') as f:
      for block in gams.get('blocks', keyFormat=KeyFormat.FLAT):
          f.write('$setglobal curSheet "' + block + '"\\n$include one.inc\\n')
$offEmbeddedCode
$onmulti
$include 'sheets.inc'
$offmulti
$gdxout "%gams.scrdir%\\check.gdx"
$unload check input
$gdxout
Set found, names;
$gdxin "%gams.scrdir%\\check.gdx"
$load found<check.dim1 names<input.dim7
$gdxin
abort$(card(found) <> card(blocks)) "wrong blocks", found;
"""
    ONE = """$onEmbeddedCode Connect:
- PandasExcelReader:
    file:  '%book%.xlsx'
    symbols:
      - name: input
        rowDimension: 7
        columnDimension: 1
        range: %curSheet%!A1
      - name: check
        rowDimension: 6
        columnDimension: 0
        range: %curSheet%!A1
        type : set
- GAMSWriter:
    writeAll: True
$offEmbeddedCode
"""

    def shock(self, name="shock.xlsx", **changes):
        years = [None] * 7 + [2020, 2021, 2022]
        rows = {
            "Macro": [years, ["Macro", "gdp", "endo", "-", "-", "-", "output", 1, 2, 3],
                      ["Macro", "tfp", "exo", "-", "-", "-", "productivity", 1, 1.5, "=I3*2"],
                      ["Macro", "exo", "exo", "-", "-", "-", "-", 1]],
            "Sector shares": [years, ["Sector shares", "shr", "endo", "n", "-", "-", "share", .1, .2, .3],
                              ["Sector shares", "shr", "endo", "s", "-", "-", "share", .9, .8, .7],
                              ["Sector shares", "chi", "exo", "n", "-", "-", "shift", 1, 0, 1],
                              ["Sector shares", "exo", "exo", "-", "-", "-", "-", 1]],
            "Notes": [["not a block"]],
        }
        rows.update(changes)
        self.workbook(name, rows)
        self.write("one.inc", self.ONE)

    def test_shock_file(self):
        """Sheets merged into one parameter, checked through a GDX file, and turned into GAMS statements."""
        self.shock()
        ctx = self.gams("$setglobal book shock\n" + self.SHEETS + """
$onEmbeddedCode Python:
  with open('fix.inc', 'w') as f:
      for key in gams.get('input', keyFormat=KeyFormat.FLAT):
          if key[1] != 'exo':
              index = '","'.join([label for label in key[3:6] if label != '-'] + [key[7]])
              f.write('%s.%s("%s") = %r;\\n' % (key[1], 'fx' if key[2] == 'exo' else 'l', index, key[8]))
$offEmbeddedCode
$batinclude 'fix.inc'
Scalar nExo; nExo = sum(blocks, input(blocks,"exo","exo","-","-","-","-",t0));
""")
        self.assertEqual(ctx.vars["gdp"].level, {("2020",): 1.0, ("2021",): 2.0, ("2022",): 3.0})
        self.assertEqual(ctx.vars["tfp"].upper["2022",], 3.0)  # a formula that was never calculated
        self.assertEqual(ctx.vars["shr"].level["s", "2021"], 0.8)
        self.assertEqual(self.values(ctx, "nexo"), {(): 2.0})
        self.assertEqual(ctx.sets["names"].element_set, {(n,) for n in ("output", "productivity", "-", "share", "shift")})
        self.assertEqual(len(ctx.sets["check"].elements), 7)
        self.assertEqual(ctx.sets["check"].element_descs["macro", "gdp", "endo", "-", "-", "-"], "output")
        self.assertNotIn(("sector shares", "chi", "exo", "n", "-", "-", "shift", "2021"), ctx.params["input"].values)

    def test_a_failure_stores_nothing(self):
        years = [None] * 7 + [2020]
        bad = ["Sector shares", "shr", "endo", "n", "-", "-", "share"]
        text = self.SHEETS.replace("$offEmbeddedCode\n$onmulti", "$offEmbeddedCode\n$onmulti\n$offfiltered")
        for rows, message in (
            ([years, [*bad, 1], [*bad, 2]], r"cell Sector shares!H3 repeats the record .* of H2"),
            ([years, [*bad, "x"]], r"Sector shares!H2 holds 'x', which is not a number"),
            ([years, [*bad, True]], "not a number"),
            ([years, [*bad, "#N/A"]], "not a number"),
            ([years, [*bad, "=FOO(1)"]], "H2 holds a formula that was saved without a result"),
            ([[*years, None], [*bad, 1, 2]], "I1 is blank, but its column is not"),
            ([years, [None, *bad[1:], 1]], "A2 is blank, but its row has data"),
            ([[*years[:-1], 2050], [*bad, 1]], "Domain violation.*2050"),
            ([years, ["Unknown", *bad[1:], 1]], "Domain violation.*[Uu]nknown"),
        ):
            self.shock(**{"Sector shares": rows})
            with self.subTest(message=message):
                from opengams.lang.preprocessor import Preprocessor

                pre = Preprocessor(str(self.dir), allow_exec=True)
                with self.assertRaisesRegex(LexError, message):
                    pre.run("$setglobal book shock\n" + text)
                # the sheet Macro was read; of the failing block neither symbol has anything, also not the good one
                self.assertEqual({key[0] for key in pre.symbols.content("check")}, {"Macro"})
                self.assertEqual({key[0] for key in pre.symbols.content("input")}, {"Macro"})
                self.assertEqual([load.name for load in pre.result.loads], ["input", "check"])
                self.assertNotIn("share", pre.symbols.labels)

    def test_merge_modes(self):
        self.shock()
        read = "$setglobal book shock\n$setglobal curSheet {}\n$include one.inc\n"
        first, second = read.format("Macro"), read.format("Sector shares")
        with self.assertRaisesRegex(LexError, "already has data"):
            self.gams(self.HEAD + first + second)
        with self.assertRaisesRegex(LexError, "no sheet named 'Prices'"):
            self.gams(self.HEAD + read.format("Prices"))
        for mode, blocks in (("$onmulti", {"macro", "sector shares"}), ("$onmultir", {"sector shares"})):
            ctx = self.gams(self.HEAD + f"{mode}\n" + first + second)
            self.assertEqual({key[0] for key in ctx.params["input"].values}, blocks)
        self.write("one.inc", self.ONE.replace("writeAll: True", "writeAll: True\n    mergeType: replace"))
        ctx = self.gams(self.HEAD + first + second)
        self.assertEqual({key[0] for key in ctx.sets["check"].elements}, {"sector shares"})

    def test_layouts_and_substitutions(self):
        self.workbook("b.xlsx", {
            "two": [["", "", "x", "x", "y"], ["", "", "u", "v", "u"], [], ["a", "k", 1, "EPS", 3], [None, "l", 4, None, 0],
                    ["b", "k", None, "NA", None]],
            "row": [["", "a", "b"], ["head", 5, 6], ["more", 7, 8]],
            "list": [["name", "text"], ["a", "first"], ["b", None], ["c", "third"], [2030, "year"]],
            "box": [["", 1, 2, 3], ["a", 1, 2, 3], ["b", 4, 5, 6], ["c", 7, 8, 9]]})
        ctx = self.gams(r"""
Parameter two(*,*,*,*), row(*), box(*,*), dense(*,*); Set list(*), named(*);
embeddedCode Connect:
- PandasExcelReader:
    file: .\b.xlsx
    symbols:
      - {name: two, range: two!A1, rowDimension: 2, columnDimension: 2, valueSubstitutions: {EPS: eps, "NA": .nan}}
      - {name: row, range: row!A1, rowDimension: 0}
      - {name: list, range: list!A1, columnDimension: 0, type: set, valueSubstitutions: {.nan: ''}}
      - {name: named, range: list!A1, columnDimension: 0, type: set}
      - {name: box, range: "box!A1:C3"}
      - {name: unknown, range: "box!A1"}
- GAMSWriter:
endEmbeddedCode
""")
        self.assertEqual(self.values(ctx, "two"), {("a", "k", "x", "u"): 1.0, ("a", "k", "x", "v"): EPS, ("a", "k", "y", "u"): 3.0,
                                                   ("a", "l", "x", "u"): 4.0})
        self.assertTrue(is_eps(self.values(ctx, "two")["a", "k", "x", "v"]))
        self.assertEqual(self.values(ctx, "row"), {("a",): 5.0, ("b",): 6.0})
        self.assertEqual(self.values(ctx, "box"), {("a", "1"): 1.0, ("a", "2"): 2.0, ("b", "1"): 4.0, ("b", "2"): 5.0})
        self.assertEqual([k[0] for k in ctx.sets["list"].elements], ["a", "b", "c", "2030"])
        self.assertEqual([k[0] for k in ctx.sets["named"].elements], ["a", "c", "2030"])
        for options, message in (("range: box", "needs a sheet"), ("range: box!A1, rowDimension: 0, columnDimension: 0", "both 0"),
                                 ("range: two!A1, rowDimension: 2, columnDimension: 1", "not a number"),
                                 ("range: two!A2, rowDimension: 1, columnDimension: 2", "Connect"),
                                 ("range: box!A1, type: variable", "type must be one of"),
                                 ("range: box!A1, drop: x", "option drop"), ("range: box!A1, rowDimension: -1", "invalid value")):
            with self.subTest(options=options), self.assertRaisesRegex(OpenGAMSError, message):
                self.gams("Parameter p;\nembeddedCode Connect:\n- PandasExcelReader:\n    file: b.xlsx\n    symbols:\n"
                          f"      - {{name: p, {options}}}\nendEmbeddedCode\n")

    def connect(self, symbol, kind="Parameter p(*,*)"):
        """Read ``p`` from b.xlsx with these options."""
        ctx = self.gams(f"{kind};\nembeddedCode Connect:\n- PandasExcelReader:\n    file: b.xlsx\n    symbols:\n"
                        f"      - {{name: p, {symbol}}}\n- GAMSWriter:\nendEmbeddedCode\n")
        return self.values(ctx, "p") if kind.startswith("P") else {k: t for k, t in ctx.sets["p"].element_descs.items()}

    def test_blank_cells_under_a_header_are_substituted(self):
        self.workbook("b.xlsx", {
            "one": [[None, "x", "y"], ["a", 4, None]], "wide": [[None, "x", None, "z"], ["a", 4], ["b"], [], [None, None, None, 5]],
            "deep": [[None, "x", "x"], [None, "u", "v"], [], ["a", 1, None]], "row": [[None, "x", "y"]],
            "half": [[None, "x", "x"], [None, "u", None], [], ["a", 1, None]]})
        a, b = "a", "b"
        for options, expected in (
            ("range: one!A1:C2, valueSubstitutions: {.nan: 7}", {(a, "x"): 4, (a, "y"): 7}),
            ("range: one!A1, valueSubstitutions: {.nan: 7}", {(a, "x"): 4, (a, "y"): 7}),
            ("range: one!A1:B2, valueSubstitutions: {.nan: 7}", {(a, "x"): 4}),
            ("range: one!A1", {(a, "x"): 4}), ("range: one!A1, valueSubstitutions: {.nan: .nan}", {(a, "x"): 4}),
            ("range: wide!A1:D3, valueSubstitutions: {.nan: 7}", {(a, "x"): 4, (a, "z"): 7, (b, "x"): 7, (b, "z"): 7}),
            ("range: deep!A1, columnDimension: 2, valueSubstitutions: {.nan: 7}", {(a, "x", "u"): 1, (a, "x", "v"): 7}),
            ("range: half!A1, columnDimension: 2", {(a, "x", "u"): 1}),
            ("range: row!A1:C2, rowDimension: 0, valueSubstitutions: {.nan: 7}", {("x",): 7, ("y",): 7}),
        ):
            with self.subTest(options=options):
                stars = ",".join("*" * len(next(iter(expected))))
                self.assertEqual(self.connect(options, f"Parameter p({stars})"), expected)
        self.assertEqual(self.connect("range: one!A1, type: set, valueSubstitutions: {.nan: none}", "Set p(*,*)"),
                         {(a, "x"): "4", (a, "y"): "none"})
        for options, message in (("range: half!A1, columnDimension: 2, valueSubstitutions: {.nan: 7}", "C2 is blank"),
                                 ("range: one!A1, valueSubstitutions: {99: text}", "'text' is not a number"),
                                 ("range: one!A1, valueSubstitutions: {yes: 1}", "True is not a number or text")):
            with self.subTest(options=options), self.assertRaisesRegex(OpenGAMSError, message):
                self.connect(options)

    def test_numbers_that_are_not_finite(self):
        import openpyxl

        self.workbook("b.xlsx", {"one": [[None, "x", "y"], ["a", 4, 5]]})
        load = openpyxl.load_workbook
        for at, bad, message in (("C2", math.inf, "C2 holds a number that is not finite"), ("C2", -math.inf, "C2"),
                                 ("C2", math.nan, "C2 holds a number that is not finite"), ("C1", math.inf, "C1"), ("A2", math.nan, "A2")):
            def patched(*args, **options):
                book = load(*args, **options)
                book["one"][at]._value = bad
                return book

            with self.subTest(at=at, bad=bad), mock.patch("openpyxl.load_workbook", patched):
                with self.assertRaisesRegex(OpenGAMSError, message):
                    self.connect("range: one!A1")
                if bad == math.inf and at == "C2":  # asked for, it is GAMS's INF
                    self.assertEqual(self.connect("range: one!A1, valueSubstitutions: {.inf: inf}")[("a", "y")], math.inf)
        # a file can hold one, too: a number beyond the range of floats
        with zipfile.ZipFile(self.dir / "b.xlsx") as archive:
            parts = {name: archive.read(name) for name in archive.namelist()}
        with zipfile.ZipFile(self.dir / "b.xlsx", "w") as archive:
            for name, data in parts.items():
                archive.writestr(name, data.replace(b"<v>5</v>", b"<v>1E+999</v>"))
        with self.assertRaisesRegex(OpenGAMSError, "C2 holds a number that is not finite"):
            self.connect("range: one!A1")

    def test_export_from_embedded_python(self):
        """Both spellings of ConnectDatabase write sheets that the reader gets back; other cells of the workbook stay."""
        old = [None] * 7 + ["old", "old", "old", None, "kept"]  # three of them inside the new table
        self.workbook("out.xlsx", {"Macro": [[None] * 12 + ["note"], old, old], "other": [["=1+1"]]})
        self.write("one.inc", self.ONE)
        ctx = self.gams("""
$setglobal book out
Set blocks / Macro, "Sector shares" /; Parameter out(*,*,*,*,*,*,*,*); Singleton Set cur(blocks);
embeddedCode Python:
  from gams.connect import ConnectDatabase
  from gams_connect.connectdatabase import ConnectDatabase as Old
pauseEmbeddedCode
loop(blocks,
  cur(blocks) = yes;
  continueEmbeddedCode:
    block = list(gams.get('cur', keyFormat=KeyFormat.FLAT))[0]
    gams.set('out', [(block, 'gdp', 'endo', '-', '-', '-', 'output', str(2020 + n), n + 0.5) for n in range(3)]
             + [(block, 'tfp', 'exo', '-', '-', '-', 'productivity', '2021', 7)])
    sheet = {'name': 'out', 'range': block + '!A1'}
    if block == 'Macro':
        cdb = ConnectDatabase(gams._system_directory, ecdb=gams)
        cdb.execute({'GAMSReader': {'symbols': [{'name': 'out'}]}})
        cdb.execute({'ExcelWriter': {'file': 'out.xlsx', 'symbols': [sheet]}})
    else:
        cdb = Old(gams._system_directory, gams)
        cdb.exec_task({'GAMSReader': {'symbols': [{'name': 'out'}]}})
        cdb.exec_task({'PandasExcelWriter': {'file': 'out.xlsx', 'symbols': [
            {**sheet, 'toExcelArguments': {'merge_cells': False}}]}})
  pauseEmbeddedCode
);
""")
        self.assertEqual(len(self.values(ctx, "out")), 8)  # stored without being listed: $onECImplicitLoad is the default
        import openpyxl

        book = openpyxl.load_workbook(self.dir / "out.xlsx")
        self.assertEqual([book["Macro"][cell].value for cell in ("H2", "H3", "I3", "J3", "L3")], [0.5, None, 7, None, "kept"])
        self.assertEqual((book["Macro"]["M1"].value, book["other"]["A1"].value), ("note", "=1+1"))
        book["Macro"].delete_cols(11, 3)
        book.save(self.dir / "out.xlsx")
        ctx = self.gams("$setglobal book out\n" + self.SHEETS)
        self.assertEqual(self.values(ctx, "input")["sector shares", "gdp", "endo", "-", "-", "-", "output", "2022"], 2.5)
        for task, message in (("{'ExcelWriter': {'file': 'a.xlsx', 'symbols': [{'name': 'zz'}]}}", "not in the Connect database"),
                              ("{'SQLWriter': {}}", "agent SQLWriter")):
            with self.subTest(task=task), self.assertRaisesRegex(OpenGAMSError, message):
                self.gams("embeddedCode Python:\nfrom gams.connect import ConnectDatabase\n"
                          f"ConnectDatabase('', ecdb=gams).execute({task})\nendEmbeddedCode\n")


if __name__ == "__main__":
    unittest.main()
