"""solveLink and handles, the ETL agents of GAMS Connect, wider options and model attributes, and issue #37.

GAMS is not needed. The expected return codes, option ranges and agent options come from its public documentation.
"""

import csv
import importlib.util
import json
import math
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import opengams.cli
import opengams.studio.server
from opengams.errors import EvaluationError, NotSupportedError, OpenGAMSError, SolverError
from opengams.gdx.binary import GdxFile, write_gdx
from opengams.gdx.connect import parse_yaml
from opengams.gdx.model import EPS, NA, UNDF, GdxSymbol, is_eps, is_na
from opengams.lang.preprocessor import scratch_dir
from opengams.lang.runtime import GAMSRuntime
from opengams.solvers.registry import DEFAULT_REGISTRY, solve_problem
from opengams.studio.server import handle_export_request, handle_run_request

HAS_OPENPYXL = importlib.util.find_spec("openpyxl") is not None

LP = "Positive Variable x; Variable z; Equations o, c; o.. z =e= 2*x; c.. x =l= cap; Model m / all /;\n"


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(os.path.realpath(temp.name))
        threads = set(threading.enumerate())
        self.addCleanup(lambda: self.assertEqual(set(threading.enumerate()) - threads, set(), "leaked threads"))

    def gams(self, source, **options):
        self.runtime = GAMSRuntime(base_dir=str(self.dir), **{"allow_exec": True, **options})
        return self.runtime.run_source(source)

    def studio(self, source):
        return self.gams(source, allow_exec=False, allow_file_io=False)

    def fails(self, message, source, error=OpenGAMSError, **options):
        with self.assertRaisesRegex(error, message):
            self.gams(source, **options)

    def values(self, ctx, name):
        return dict(ctx.params[name].values)

    def scalars(self, ctx, *names):
        return [ctx.params[name.lower()].get(()) for name in names]


class Gate:
    """Stands in for the solvers: solves start when they should, but only end once the gate is open."""

    def __init__(self):
        self.open, self.lock, self.running, self.most = threading.Event(), threading.Lock(), 0, 0

    def __call__(self, problem, solver):
        with self.lock:
            self.running += 1
            self.most = max(self.most, self.running)
        self.open.wait(20)
        with self.lock:
            self.running -= 1
        return solve_problem(problem, solver)

    def gams(self, case, source):
        """Run a program that opens the gate with ``put_utility 'log' / 'open';``."""
        opens = mock.patch.object(GAMSRuntime, "_print", lambda runtime, text: self.open.set() if text == "open" else None)
        with opens:
            return case.gams(source, solve_callback=self)


class Handles(Case):
    MODELS = {
        "lp max z": (LP, "z", lambda k: 2.0 * k),
        "mip max z": ("Integer Variable x; Variable z; Equations o, c; o.. z =e= 2*x; c.. x =l= cap + 0.5; x.up = 50; "
                      "Model m / all /;", "z", lambda k: 2.0 * k),
        "nlp min z": ("Positive Variable x; Variable z; Equation o; o.. z =e= sqr(x - cap); x.up = 50; Model m / all /;",
                      "x", lambda k: k),
        "qcp min z": ("Positive Variable x; Variable z; Equation o; o.. z =e= sqr(x) - 2*cap*x; x.up = 50; Model m / all /;",
                      "x", lambda k: k),
        "cns": ("Variable x; Equation o; o.. x*x*x =e= cap; x.l = 1; Model m / all /;", "x", lambda k: k ** (1 / 3)),
        "mcp": ("Positive Variable x; Equation o; o.. x*x =g= cap; x.l = 1; Model m / o.x /;", "x", lambda k: k ** 0.5),
        "minlp min z": ("Integer Variable x; Variable z; Equation o; o.. z =e= sqr(x - cap); x.up = 9; Model m / all /;",
                        "x", lambda k: k),
    }
    # The collection loop of the GAMS documentation
    LOOP = """
Set p / p1*p5 /;  Parameter h(p), res(p), stat(p);  Scalar cap / 1 /, before, level;
{model}
{link}
loop(p,  cap = ord(p);  Solve m using {how};  h(p) = m.handle);
cap = 1000;  before = m.modelstat;  level = {var}.l;
repeat
  loop(p$handleCollect(h(p)),
    res(p) = {var}.l;  stat(p) = m.modelstat;
    display$handleDelete(h(p)) 'trouble deleting handles';
    h(p) = 0;
  );
  display$readyCollect(h, 100) 'Problem waiting for next instance to complete';
until card(h) = 0 or timeelapsed > 100;
"""

    def test_every_model_type_in_parallel(self):
        for how, (model, var, expected) in self.MODELS.items():
            for link in ("m.solveLink = 3;", "option solveLink = 6;", "m.solveLink = %solveLink.asyncSimulate%;",
                         "m.solveLink = %solvelink.THREADSSIMULATE%;"):
                with self.subTest(how=how, link=link):
                    ctx = self.gams(self.LOOP.format(model=model, link=link, how=how, var=var))
                    got = self.values(ctx, "res")
                    self.assertEqual(len(got), 5)
                    for k in range(1, 6):  # each with the data of its own solve
                        self.assertAlmostEqual(got[(f"p{k}",)], expected(k), places=4)
                    self.assertEqual(len(ctx.solves), 5)
                    self.assertEqual(self.scalars(ctx, "before")[0] == 0.0, "imul" not in link.lower())

    def test_nothing_changes_before_the_collection(self):
        for link, timeout in ((3, 5.0), (6, 4.0)):
            with self.subTest(link=link):
                ctx = Gate().gams(self, f"""
Scalar cap / 3 /, s1, s2, s3, c1, c2, r1, r2, r3, r4, l1, l2, m1, m2, o1, o2, n, d1, d2, l3, h1, h2, again;
{LP} x.l = 7; x.m = 5; m.solveLink = {link}; c.m = 4;
Solve m using lp max z;  h1 = m.handle;
cap = 50;  s1 = handleStatus(h1);  c1 = handleCollect(h1);  r1 = readyCollect(h1, 0.01);  r4 = readyCollect(m.handle, 0);
l1 = x.l;  m1 = x.m + c.m;  o1 = m.modelStat + m.objVal + m.solveStat + m.numEqu;
put_utility 'log' / 'open';
r2 = readyCollect(h1);  s2 = handleStatus(h1);  l3 = x.l;
c2 = handleCollect(h1);  l2 = x.l;  m2 = c.m;  o2 = m.objVal;  n = m.numEqu;
x.l = 9;  again = handleCollect(h1);
d1 = handleDelete(h1);  d2 = handleDelete(h1);  s3 = handleStatus(h1);  r3 = readyCollect(h1, 1);
""")
                self.assertEqual(self.scalars(ctx, "s1", "c1", "r1", "r4", "l1", "m1", "o1"), [1.0, 0.0, timeout, timeout, 7.0, 9.0, 0.0])
                self.assertEqual(self.scalars(ctx, "r2", "s2", "l3"), [0.0, 2.0, 7.0])
                self.assertEqual(self.scalars(ctx, "c2", "l2", "m2", "o2", "n", "again"), [1.0, 3.0, 2.0, 6.0, 2.0, 1.0])
                self.assertEqual(self.scalars(ctx, "d1", "d2", "s3", "r3"), [0.0, 2.0, 0.0, 1.0])
                self.assertEqual((ctx.vars["x"].level[()], len(ctx.solves)), (3.0, 1))

    def test_constants_that_floats_lose_are_checked_with_the_data_of_the_solve(self):
        # the exact form of the equation is evaluated while the program has already changed big
        model = ("Scalar big / 1e16 /, h, ms; Variables x, z; Equations o, e; o.. z =e= x; e.. x =e= (big + 1) - big;"
                 "Model m / all /; x.lo = -9; x.up = 9;\n")
        ctx = self.gams(model + "Solve m using lp min z; ms = m.modelStat;")
        sync = self.scalars(ctx, "ms")
        ctx = Gate().gams(self, model + "m.solveLink = 6; Solve m using lp min z; h = m.handle; big = 0;\n"
                          "put_utility 'log' / 'open'; h = readyCollect(h); h = handleCollect(m.handle); ms = m.modelStat;")
        self.assertEqual((self.scalars(ctx, "ms"), sync), ([7.0], [7.0]))

    def test_limit_on_concurrent_solves(self):
        source = ("Set p / p1*p6 /; Scalar cap / 1 /, h; " + LP + "option threadsAsync = {}; m.solveLink = 6;\n"
                  "loop(p, Solve m using lp max z; h = sleep(0.02); put_utility$(ord(p) = {}) 'log' / 'open');")
        for limit, expected in ((1, 1), (2, 2), (4, 4)):
            with self.subTest(limit=limit):
                gate = Gate()
                gate.gams(self, source.format(limit, 6))
                self.assertEqual(gate.most, expected)
        with mock.patch.object(os, "cpu_count", lambda: 3):
            for limit, expected in ((0, 3), (-1, 2), (-2, 1), (-9, 1)):
                with self.subTest(limit=limit):
                    gate = Gate()
                    gate.gams(self, source.format(limit, 6))
                    self.assertEqual(gate.most, expected)
        gate = Gate()  # a new limit waits for the solves under the old one
        gate.gams(self, source.format(2, 6) + "option threadsAsync = 3; Solve m using lp max z;")
        self.assertEqual(gate.most, 2)

    def test_solves_that_fail(self):
        def broken(problem, solver):
            raise SolverError("out of order")

        head = f"Scalar cap / 1 /, s, got, r, e; {LP} m.solveLink = 3; x.l = 4;\nSolve m using lp max z;\nr = readyCollect(m.handle);"
        collect = "s = handleStatus(m.handle); got = handleCollect(m.handle); got = got + handleCollect(m.handle); e = execError;"
        ctx = self.gams(f"{head}{collect} execError = 0;", solve_callback=broken)
        self.assertEqual(self.scalars(ctx, "r", "s", "got", "e"), [0.0, 3.0, 0.0, 1.0])
        self.assertEqual((ctx.vars["x"].level[()], ctx.solves), (4.0, []))
        self.assertIn("(line 3) failed: out of order", "\n".join(ctx.log))
        self.fails("execution error", head + collect, solve_callback=broken)  # unless the program resets execError
        self.fails("the solve failed: out of order", head + "execute_loadhandle m;", EvaluationError, solve_callback=broken)
        for link in (4, 7):  # these wait, so the error stops the program, as that of an ordinary solve does
            self.fails("out of order", f"Scalar cap / 1 /; {LP} m.solveLink = {link}; Solve m using lp max z;", solve_callback=broken)
        self.fails("Unknown solver", head.replace("m.solveLink", "option lp = nosuch; m.solveLink") + "execute_loadhandle m;")

    def test_codes_for_what_is_not_a_handle(self):
        ctx = self.gams("""
Set i / a, b /; Parameter none(i), bad(i) / a 1.5 /, gone(i) / b 77 /;
Scalars s0, s1, s2, c0, r1, r2, r3, d0, d1, e1, u1, u2, e2;
s0 = handleStatus(0); s1 = handleStatus(99); s2 = handleStatus(na); c0 = handleCollect(0) + handleCollect(12);
r1 = readyCollect(none); r2 = readyCollect(bad); r3 = readyCollect(gone, 5);
d0 = handleDelete(0); d1 = handleDelete(77); e1 = execError; execError = 0;
u1 = handleSubmit(-1); u2 = handleSubmit(77); e2 = execError; execError = 0;
""")
        self.assertEqual(self.scalars(ctx, "s0", "s1", "s2", "c0"), [0.0, 0.0, 0.0, 0.0])
        self.assertEqual(self.scalars(ctx, "r1", "r2", "r3"), [2.0, 3.0, 1.0])
        self.assertEqual(self.scalars(ctx, "d0", "d1", "e1", "u1", "u2", "e2"), [1.0, 2.0, 1.0, 1.0, 2.0, 2.0])
        for call, message in (("readyCollect(1)", "needs a parameter"), ("readyCollect(i)", "needs a parameter"),
                              ("readyCollect(p, -1)", "cannot wait"), ("readyCollect(p, na)", "cannot wait"),
                              ("readyCollect(p, 1, 2)", "needs a parameter"), ("handleStatus()", "argument"),
                              ("handleCollect(1, 2)", "argument")):
            with self.subTest(call=call):
                self.fails(message, f"Set i / a /; Parameter p(i) / a 1 /; Scalar r; r = {call};", EvaluationError)
        self.fails("cannot be used in an equation", "Variables x, z; Equation e; e.. z =e= x*handleStatus(1); Model m / e /; Solve m using lp min z;")

    def test_submit_again(self):
        calls = []

        def flaky(problem, solver):
            calls.append(problem)
            if len(calls) == 1:
                raise SolverError("not now")
            return solve_problem(problem, solver)

        ctx = self.gams(f"Scalar cap / 2 /, a, b, got; {LP} m.solveLink = 3; Solve m using lp max z; a = readyCollect(m.handle);\n"
                        "a = handleStatus(m.handle); b = handleSubmit(m.handle); got = readyCollect(m.handle); got = handleCollect(m.handle);",
                        solve_callback=flaky)
        self.assertEqual((self.scalars(ctx, "a", "b", "got"), ctx.vars["x"].level[()]), ([3.0, 0.0, 1.0], 2.0))

    def test_execute_loadhandle(self):
        ctx = self.gams(f"""
Set p / p1*p3 /; Parameter h(p), res(p), stat(p), number(p); Scalar cap, r;
{LP} m.solveLink = 3;
loop(p, cap = ord(p); Solve m using lp max z; h(p) = m.handle; number(p) = m.number);
repeat r = readyCollect(h); r = sum(p$(handleStatus(h(p)) = %handleStatus.ready%), 1); until r = 3;
loop(p$(handleStatus(h(p)) = 2), m.handle = h(p); execute_loadhandle m; res(p) = z.l; stat(p) = m.modelStat);
""", allow_exec=False)
        self.assertEqual(list(self.values(ctx, "res").values()), [2.0, 4.0, 6.0])
        self.assertEqual((set(self.values(ctx, "stat").values()), list(self.values(ctx, "number").values())), ({1.0}, [1.0, 2.0, 3.0]))
        head = f"Scalar cap / 1 /; {LP} Model other / all /;"
        for tail, message in (("execute_loadhandle m;", "m.handle = 0 is unknown"), ("execute_loadhandle cap;", "name of one model"),
                              ("execute_loadhandle;", "name of one model"), ("execute_loadhandle 'a.gdx' m;", "name of one model"),
                              ("m.solveLink = 3; Solve m using lp max z; other.handle = m.handle; execute_loadhandle other;", "belongs to model m")):
            with self.subTest(tail=tail):
                self.fails(message, head + tail, EvaluationError)
        with self.assertRaisesRegex(EvaluationError, "not ready yet"):
            gate = Gate()
            threading.Timer(0.3, gate.open.set).start()
            self.gams(head + "m.solveLink = 3; Solve m using lp max z; execute_loadhandle m;", solve_callback=gate)
        time.sleep(0.05)  # for the thread of the timer

    def test_two_models_and_symbols_they_share(self):
        ctx = self.gams("""
Variables x, y, z; Equations a, b, oa, ob; Scalars ha, hb, r, first, second, xa, untouched / 0 /;
a.. x =e= 1; b.. y =e= 2; oa.. z =e= x; ob.. z =e= y; Model ma / a, oa /, mb / b, ob /;
option solveLink = 6; x.l = -1; y.l = -1;
Solve ma using lp min z; ha = ma.handle; Solve mb using lp min z; hb = mb.handle;
r = readyCollect(hb); r = handleCollect(hb); first = z.l; untouched = x.l + ma.modelStat;
r = readyCollect(ha); r = handleCollect(ha); second = z.l;
""")
        self.assertEqual(self.scalars(ctx, "first", "untouched", "second"), [2.0, -1.0, 1.0])

    def test_synchronous_modes_have_no_handle(self):
        for link in (0, 1, 2, 5):
            ctx = self.gams(f"Scalar cap / 1 /, h / 9 /, u; {LP} m.solveLink = {link}; Solve m using lp max z; h = m.handle; u = m.linkUsed;")
            self.assertEqual((self.scalars(ctx, "h", "u"), ctx.vars["z"].level[()]), ([0.0, float(link)], 2.0))
            self.assertIsNone(self.runtime.grid._pool)

    def test_invalid_values(self):
        for value, message in (("8", "between 0 and 7"), ("-1", "between 0 and 7"), ("2.5", "finite integer"), ("inf", "finite integer"),
                               ("na", ""), ("undf", "finite integer")):
            if value != "na":
                with self.subTest(value=value):
                    self.fails(message, f"$onUNDF\nScalar cap / 1 /; {LP} m.solveLink = {value};", EvaluationError)
        for value in ("8", "-1", "2.5", "threads"):
            with self.subTest(option=value):
                self.fails("solvelink", f"option solveLink = {value};", EvaluationError)

    def test_workers_end_with_the_program(self):
        # tearDown looks for threads that are left
        many = f"Set p / p1*p9 /; Scalar cap / 1 /; {LP} m.solveLink = 6; loop(p, Solve m using lp max z);"
        ctx = self.gams(many)
        self.assertIn("9 asynchronous solve(s) ended without handleCollect: m (handle 1), m (handle 2)", ctx.log[-1])
        self.assertEqual((ctx.solves, ctx.vars["z"].level[()]), ([], 0.0))
        self.fails("Aborted", many + "abort 'now';", EvaluationError)
        started = time.monotonic()  # solves that have not started are given up
        gate = Gate()
        threading.Timer(0.2, gate.open.set).start()
        with self.assertRaisesRegex(EvaluationError, "Aborted"):
            self.gams("option threadsAsync = 1;" + many + "abort 'now';", solve_callback=gate)
        self.assertLess(time.monotonic() - started, 5.0)
        time.sleep(0.05)

    def test_check_runs_and_studio(self):
        source = self.LOOP.format(model=LP, link="m.solveLink = 3;", how="lp max z", var="z").replace("$handleDelete", "$0*handleDelete")
        ctx = self.gams(source.replace("display$0*handleDelete(h(p)) 'trouble deleting handles';", ""), check_only=True)
        self.assertEqual({s.result.solver_name for s in ctx.solves}, {"check-only"})
        status, data = handle_run_request({"source": self.LOOP.format(model=LP, link="m.solveLink = 6;", how="lp max z", var="z")})
        self.assertEqual((status, len(data["solves"])), (200, 5))
        status, data = handle_export_request({"source": source.replace("$0*", "$"), "format": "lp"})
        self.assertEqual(status, 200, data)

    def test_hold_fixed(self):
        model = (f"Scalar cap / 4 /, n, r; {LP} Variable y; Equation f; f.. y =e= 1; y.fx = 1; Model q / all /; q.holdFixed = 1;\n"
                 "{} Solve q using lp max z; r = readyCollect(q.handle); r = handleCollect(q.handle); n = q.numVar;")
        self.assertEqual(self.scalars(self.gams(model.format("q.solveLink = 3;")), "n"), [3.0])
        self.assertIn("holdFixedAsync", "\n".join(self.runtime.ctx.log))
        self.assertEqual(self.scalars(self.gams(model.format("q.solveLink = 3; option holdFixedAsync = 1;")), "n"), [2.0])
        self.assertEqual(self.scalars(self.gams(model.format("q.solveLink = 5; execError = 0;")), "n"), [2.0])


class Options(Case):
    def test_accepted(self):
        self.gams("""
option threads = 2, threads = -1, threadsAsync = 4, solveLink = 2, optCr = 0.1, optCa = 0, iterLim = 1e6, resLim = 1e10, domLim = 5,
  nodLim = 0, holdFixed = 1, limRow = 0, limCol = 10, solPrint = off, solPrint = silent, sysOut = on, decimals = 8, seed = 1,
  execSeed = 7, savePoint = 0, bRatio = 0.5, workSpace = 64, profile = 0, profileTol = 0.1, sparseRun = 1, asyncSolLst = 1, eject,
  forLim = 10, integer1 = -3, real5 = 2.5, reform = 100, requestMarginals = -1, holdFixedAsync = 0, checkErrorLevel = 1,
  sys11 = 1, measure, memoryStat, dispWidth = 20, solSlack = 1, strictSingleton = 0, mcpRHoldFx = 1;
option lp = highs, mip = cplex, rmip = default, nlp = conopt, dnlp = ipopt, qcp = gurobi, cns = path, mcp = path, minlp = sbb,
  miqcp = scip, rminlp = conopt, rmiqcp = conopt, solver = default;
""")
        options = self.runtime.ctx.options
        self.assertEqual({k: options[k] for k in ("threads", "threadsasync", "iterlim", "solprint", "sysout", "integer1", "real5")},
                         {"threads": -1, "threadsasync": 4, "iterlim": 1000000, "solprint": 2, "sysout": 1, "integer1": -3, "real5": 2.5})
        self.assertNotIn("rmip", options)

    def test_refused(self):
        for option, message in (
            ("nosuch = 1", "Unknown or unsupported option 'nosuch'"), ("resLim = -1", "non-negative"), ("iterLim = 1.5", "finite integer"),
            ("iterLim", "finite integer"), ("optCr = na", "finite numeric"), ("optCr = inf", "finite numeric"), ("optCa = -0.1", "non-negative"),
            ("nodLim = -1", "non-negative"), ("domLim = -1", "non-negative"), ("decimals = 9", "between 0 and 8"),
            ("savePoint = 5", "between 0 and 4"), ("solPrint = loud", "solprint"), ("solPrint = 3", "between 0 and 2"),
            ("sysOut = maybe", "sysout"), ("threads = 1.5", "finite integer"), ("threads = many", "finite integer"),
            ("threadsAsync = 0.5", "finite integer"), ("holdFixed = 2", "between 0 and 1"), ("asyncSolLst = 2", "between 0 and 1"),
            ("bRatio = -1", "non-negative"), ("workSpace = -1", "non-negative"), ("limRow = 0.5", "finite integer"),
            ("seed = -1", "non-negative"), ("requestMarginals = 3", "between -1 and 2"), ("lp = 5", "name of a solver"),
            ("solveOpt = clear", "not supported"), ("zeroToEps = 1", "Unknown or unsupported"), ("eps = 1", "Unknown or unsupported"),
        ):
            with self.subTest(option=option):
                self.fails(message, f"option {option};", EvaluationError)
        head = f"Scalar cap / 1 /; {LP}$onUNDF\n"
        for attribute, message in (("threads = 0.5", "finite integer"), ("resLim = -1", "non-negative"), ("optCr = undf", "finite numeric"),
                                   ("iterLim = inf", "finite integer"), ("holdFixed = 3", "between 0 and 1"), ("savePoint = 9", "between 0 and 4"),
                                   ("solPrint = 5", "between 0 and 2"), ("solveOpt = 0", "not supported"), ("nosuch = 1", "nosuch"),
                                   ("nodLim = -5", "non-negative")):
            with self.subTest(attribute=attribute):
                self.fails(message, f"{head}m.{attribute};", EvaluationError)

    def test_attributes_before_a_solve(self):
        ctx = self.gams(f"Scalars cap / 1 /, a, b, q, d, e, f, g, i, j, k, l; {LP}"
                        "a = m.solveLink; b = m.solPrint; q = m.bRatio; option threads = 3, resLim = 50, solPrint = silent, integer2 = 8;\n"
                        "d = m.threads; m.threads = 2; e = m.threads; m.threads = na; f = m.threads; g = m.solPrint; i = m.integer2;\n"
                        "m.resLim = 9; j = m.resLim; m.solPrint = %solPrint.silent%; k = m.solPrint; l = %solveOpt.merge% + %solPrint.quiet%;")
        self.assertEqual(self.scalars(ctx, *"abqdefgijkl"), [2.0, 1.0, 0.25, 3.0, 2.0, 3.0, 2.0, 8.0, 9.0, 2.0, 3.0])

    KNAPSACK = """
Set i / i1*i12 /; Binary Variable x(i); Variable z; Equations o, c; Parameter v(i), w(i);
v(i) = 10 + mod(7*ord(i), 11); w(i) = 5 + mod(5*ord(i), 7);
o.. z =e= sum(i, v(i)*x(i)); c.. sum(i, w(i)*x(i)) =l= 31.5; Model m / all /;
"""

    def test_attributes_after_a_solve(self):
        names = "number line linkUsed procUsed numDVar numNZ numNOpt objEst absGap relGap etSolve etSolver marginals meanInfes nodUsd".split()
        read = "Scalars " + ", ".join(f"a_{n}" for n in names) + ";\n" + "".join(f"a_{n} = m.{n};\n" for n in names)
        for solver in ("bnb", "highs", "scipy", "glpk"):
            if not DEFAULT_REGISTRY._solvers[solver].is_available():
                continue
            with self.subTest(solver=solver):
                ctx = self.gams(self.KNAPSACK + "option optCr = 0, optCa = 0; m.number = 4; Solve m using mip max z;\n" + read, forced_solver=solver)
                got = {n: self.scalars(ctx, f"a_{n}")[0] for n in names}
                self.assertEqual([got[n] for n in ("number", "linkUsed", "procUsed", "numDVar", "numNZ", "numNOpt", "marginals", "meanInfes")],
                                 [5.0, 2.0, 2.0, 12.0, 25.0, 0.0, got["marginals"], 0.0])
                self.assertEqual(got["line"], ctx.solves[0].line)
                self.assertAlmostEqual(got["objEst"], ctx.vars["z"].level[()], places=5)
                self.assertLess(max(got["absGap"], got["relGap"]), 1e-5)
                self.assertGreaterEqual(got["etSolve"], got["etSolver"])
        # without discrete variables no bound is known, and nonlinear terms count as entries of the matrix
        ctx = self.gams("Variables x, y, z; Equation o; o.. z =e= sqr(x) + sqr(y); Model m / o /; Solve m using nlp min z;" + read)
        got = {n: self.scalars(ctx, f"a_{n}")[0] for n in names}
        self.assertTrue(all(is_na(got[n]) for n in ("objEst", "absGap", "relGap")))
        self.assertEqual((got["procUsed"], got["numNZ"], got["numDVar"]), (4.0, 3.0, 0.0))

    def test_objective_bound_of_a_search_that_stops(self):
        for solver in ("bnb", "highs", "scipy"):
            if not DEFAULT_REGISTRY._solvers[solver].is_available():
                continue
            for sense, sign in (("max", 1.0), ("min", -1.0)):
                with self.subTest(solver=solver, sense=sense):
                    source = self.KNAPSACK.replace("sum(i, v(i)*x(i))", f"{sign}*sum(i, v(i)*x(i))")
                    best = self.gams(source + f"option optCr = 0; Solve m using mip {sense} z;").vars["z"].level[()]
                    ctx = self.gams(source + f"Scalars est, obj; option optCr = 0.5; Solve m using mip {sense} z; est = m.objEst; obj = m.objVal;",
                                    forced_solver=solver)
                    est, obj = self.scalars(ctx, "est", "obj")
                    self.assertGreaterEqual(sign * est, sign * best - 1e-6)
                    self.assertLessEqual(sign * obj, sign * best + 1e-6)
        ctx = self.gams("Integer Variable n; Variable z; Equation o; o.. z =e= sqr(n - 2.5); n.up = 9; Model m / o /;\n"
                        "Scalar est; Solve m using minlp min z; est = m.objEst;")
        self.assertAlmostEqual(self.scalars(ctx, "est")[0], 0.25, places=5)

    def test_node_and_loop_limits(self):
        for solver in ("bnb", "highs", "scipy"):
            if not DEFAULT_REGISTRY._solvers[solver].is_available():
                continue
            with self.subTest(solver=solver):
                ctx = self.gams(self.KNAPSACK + "option optCr = 0; m.nodLim = 1; Solve m using mip max z;", forced_solver=solver)
                self.assertLessEqual(ctx.solves[0].result.nodes, 2)
                ctx = self.gams(self.KNAPSACK + "option optCr = 0; m.nodLim = 0; Solve m using mip max z;", forced_solver=solver)
                self.assertEqual(ctx.solves[0].result.model_status, 1)  # 0 is not a limit
        for loop in ("while(1, a = a + 1);", "repeat(a = a + 1; until 0);", "repeat a = a + 1; until 0;", "for(a = 1 to 99, b = a);"):
            with self.subTest(loop=loop):
                self.fails(r"limit \(20\)", f"Scalars a / 0 /, b; option forLim = 20; {loop}", EvaluationError)

    def test_threads_reach_highs(self):
        if not DEFAULT_REGISTRY._solvers["highs"].is_available():
            self.skipTest("needs highspy")
        for threads in (1, 2, -1, 0, 3):
            for link in (5, 6):
                ctx = self.gams(self.KNAPSACK + f"m.threads = {threads}; m.solveLink = {link}; Solve m using mip max z;\n"
                                "Scalar r; r = readyCollect(m.handle); r = handleCollect(m.handle);", forced_solver="highs")
                self.assertEqual(ctx.solves[0].result.model_status, 1, (threads, link))

    def test_solver_attributes_without_effect_are_announced(self):
        ctx = self.gams(f"Scalar cap / 1 /; {LP} m.cutoff = 5; m.priorOpt = 1; m.cheat = 0; Solve m using lp max z;")
        log = "\n".join(ctx.log)
        self.assertRegex(log, "m.cutoff has no effect")
        self.assertRegex(log, "m.prioropt has no effect")
        self.assertNotIn("cheat", log)

    def test_check_error_level(self):
        self.gams("execute 'exit 3';")
        self.fails("return code 3", "option checkErrorLevel = 1; execute 'exit 3';", EvaluationError)

    def test_save_point(self):
        source = ("Set i / a, B /; Scalar cap / 3 /, r; Positive Variable x(i); Variable z; Equations o, c(i); o.. z =e= sum(i, x(i));\n"
                  "c(i).. x(i) =l= cap$sameas(i,'a'); Model m / all /; x.l(i) = 9; {} Solve m using lp max z; cap = 4;\n{} Solve m using lp max z; {}\n")
        load = "x.l(i) = 9; z.l = 9; execute_loadpoint 'm_p{}.gdx'; r = 100*x.l('a') + 10*x.l('B') + z.l;"
        for setting, files, number, expected in (
            ("m.savePoint = 1;", ["m_p.gdx"], "", 404.0), ("option savePoint = 2;", ["m_p1.gdx", "m_p2.gdx"], "1", 303.0),
            ("option savePoint = 1; m.savePoint = 0;", [], None, None),
        ):
            with self.subTest(setting=setting):
                for old in self.dir.glob("*.gdx"):
                    old.unlink()
                ctx = self.gams(source.format(setting, "", load.format(number) if files else ""), allow_exec=False)
                self.assertEqual(sorted(p.name for p in self.dir.iterdir()), files)
                if files:
                    self.assertEqual(self.scalars(ctx, "r"), [expected])
                    with GdxFile(str(self.dir / files[-1])) as file:
                        self.assertEqual({s.name: s.kind for s in file.symbols.values()}, {"z": "var", "x": "var", "o": "equ", "c": "equ"})
                        self.assertEqual(file.load("x").records[("B",)], (0.0, 0.0, 0.0, math.inf, 1.0))
        # the number is that of the submission; 1 keeps the solution that was collected last
        self.gams("Set p / 1, 2 /; Parameter h(p);" + source.format("option solveLink = 3, savePoint = 2;", "h('1') = m.handle;", "h('2') = m.handle;"
                  "r = readyCollect(h); repeat r = handleCollect(h('2')); until r = 1; m.savePoint = 1; repeat r = handleCollect(h('1')); until r = 1;"))
        with GdxFile(str(self.dir / "m_p2.gdx")) as two, GdxFile(str(self.dir / "m_p.gdx")) as last:
            self.assertEqual((two.load("z").records[()][0], last.load("z").records[()][0]), (4.0, 3.0))
        for file in self.dir.iterdir():
            file.unlink()
        ctx = self.gams(source.format("option savePoint = 4;", "", ""))
        self.assertEqual((list(self.dir.iterdir()), sorted(p.name for p in Path(scratch_dir()).glob("m_p*"))), ([], ["m_p1.gdx", "m_p2.gdx"]))
        for path in Path(scratch_dir()).glob("m_p*"):
            path.unlink()
        ctx = self.studio(source.format("option savePoint = 1;", "", ""))
        self.assertIn("m_p.gdx is not written", "\n".join(ctx.log))


class MergeDefaults(Case):
    """Issue #37: at run time data are merged unless the program says otherwise, at compile time $onMulti decides."""

    HEAD = "Set i / a, b, c /; Parameter new(i) / b 2 /, more(i) / c 3 /, q(i) / a 1 /;\n"
    WAYS = {
        "gams.set": "Python:\ngams.set('q', gams.db['new']{0})\n",
        "tuples": "Python:\ngams.set('q', [('b', 2.0)]{0})\n",
        "GAMSWriter in Python": ("Python:\nfrom gams.connect import ConnectDatabase\ndb = ConnectDatabase('', gams)\n"
                                 "db.execute({{'GAMSReader': {{'symbols': [{{'name': 'new'}}]}}}})\n"
                                 "db.execute({{'GAMSWriter': {{'symbols': [dict(name='new', newName='q'{0})]}}}})\n"),
        "Connect": "Connect:\n- GAMSReader: {{symbols: [{{name: new}}]}}\n- GAMSWriter: {{symbols: [{{name: new, newName: q{1}}}]}}\n",
    }
    old, new, both = {("a",): 1.0}, {("b",): 2.0}, {("a",): 1.0, ("b",): 2.0}

    def code(self, way, merge):
        return self.WAYS[way].format(f", mergeType='{merge}'" if merge else "", f", mergeType: {merge}" if merge else "")

    def test_run_time(self):
        for way in self.WAYS:
            for merge, expected in ((None, self.both), ("default", self.both), ("merge", self.both), ("replace", self.new)):
                with self.subTest(way=way, merge=merge):
                    ctx = self.gams(f"{self.HEAD}embeddedCode {self.code(way, merge)}endEmbeddedCode q\n")
                    self.assertEqual(self.values(ctx, "q"), expected)

    def test_compile_time(self):
        for way in self.WAYS:
            for merge, switch, expected in ((None, "$onMulti", self.both), (None, "$onMultiR", self.new), (None, "", None),
                                            ("merge", "", self.both), ("merge", "$onMultiR", self.both), ("replace", "$onMulti", self.new)):
                with self.subTest(way=way, merge=merge, switch=switch):
                    source = f"{self.HEAD}{switch}\n$onEmbeddedCode {self.code(way, merge)}$offEmbeddedCode q\n"
                    if expected is None:
                        self.fails("already has data|onmulti", source)
                    else:
                        self.assertEqual(self.values(self.gams(source), "q"), expected)

    def test_several_writes_in_one_block(self):
        calls = "Python:\ngams.set('q', gams.db['new'])\ngams.set('q', gams.db['more']{})\n"
        for second, expected in (("", {**self.both, ("c",): 3.0}), (", mergeType='replace'", {("c",): 3.0})):
            ctx = self.gams(f"{self.HEAD}embeddedCode {calls.format(second)}endEmbeddedCode q\n")
            self.assertEqual(self.values(ctx, "q"), expected)
        ctx = self.gams(f"{self.HEAD}$onMulti\n$onEmbeddedCode {calls.format('')}$offEmbeddedCode q\n")
        self.assertEqual(self.values(ctx, "q"), {**self.both, ("c",): 3.0})

    def test_one_json_export(self):
        for module in (opengams.cli, opengams.studio.server):
            self.assertFalse([name for name in vars(module) if "ogdx" in name and name.startswith("_")])
        model = "Set i / a /; Parameter p(i) / a 2 /; Variable x; x.l = 1;"
        (self.dir / "m.gms").write_text(model)
        self.assertEqual(opengams.cli.main(["export", str(self.dir / "m.gms"), "--format", "json", "-o", str(self.dir / "m.json")]), 0)
        status, data = handle_export_request({"source": model, "format": "json"})
        self.assertEqual((status, json.loads(data["content"])["parameters"]),
                         (200, json.loads((self.dir / "m.json").read_text())["parameters"]))


if __name__ == "__main__":
    unittest.main()
