"""solveLink and handles, the ETL agents of GAMS Connect, wider options and model attributes, and merge defaults.

GAMS is not needed. The expected return codes, option ranges and agent options come from its public documentation.
"""

import importlib.util
import json
import logging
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
from opengams import _backend
from opengams.errors import EvaluationError, NotSupportedError, OpenGAMSError, SolverError
from opengams.gdx.binary import GdxFile
from opengams.gdx.connect import parse_yaml
from opengams.gdx.model import EPS, is_eps, is_na
from opengams.lang.preprocessor import scratch_dir
from opengams.lang.runtime import MODEL_NUMBERS, MODEL_RESULT_ATTRS, GAMSRuntime
from opengams.solvers import duality
from opengams.solvers.registry import DEFAULT_REGISTRY, solve_problem
from opengams.studio.server import handle_export_request, handle_run_request

RUST = _backend.select()[1] is not None  # the engine of run_gams and GAMSRuntime here

HAS_OPENPYXL = importlib.util.find_spec("openpyxl") is not None

LP = "Positive Variable x; Variable z; Equations o, c; o.. z =e= 2*x; c.. x =l= cap; Model m / all /;\n"


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(os.path.realpath(temp.name))
        threads = set(threading.enumerate())

        def ended():
            for thread in set(threading.enumerate()) - threads:
                thread.join(1)  # its last step, after the run has seen the end of its work
            self.assertEqual(set(threading.enumerate()) - threads, set(), "leaked threads")

        self.addCleanup(ended)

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
        gate, logger = self, logging.getLogger("opengams")

        class Handler(logging.Handler):
            def emit(self, record):
                if record.getMessage() == "open":
                    gate.open.set()

        handler = Handler()
        logger.addHandler(handler)
        try:
            with mock.patch.object(logger, "level", logging.INFO):
                logger.manager._clear_cache()
                return case.gams(source, solve_callback=self)
        finally:
            logger.removeHandler(handler)
            logger.manager._clear_cache()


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
        # x is 1 as written, but floats see 0. The Python engine finds the 1, the Rust engine returns the 0
        self.assertEqual(sync, [7.0 if abs(ctx.vars["x"].level[()] - 1) <= 1e-6 else 6.0])
        ctx = Gate().gams(self, model + "m.solveLink = 6; Solve m using lp min z; h = m.handle; big = 0;\n"
                          "put_utility 'log' / 'open'; h = readyCollect(h); h = handleCollect(m.handle); ms = m.modelStat;")
        self.assertEqual(self.scalars(ctx, "ms"), sync)

    def test_limit_on_concurrent_solves(self):
        source = ("Set p / p1*p6 /; Scalar cap / 1 /, h; " + LP + "option threadsAsync = {}; m.solveLink = 6;\n"
                  "loop(p, Solve m using lp max z; h = sleep(0.02); put_utility$(ord(p) = {}) 'log' / 'open');")
        for limit, expected in ((1, 1), (2, 2), (4, 4)):
            with self.subTest(limit=limit):
                gate = Gate()
                gate.gams(self, source.format(limit, 6))
                self.assertEqual(gate.most, expected)
        with mock.patch.object(os, "cpu_count", lambda: 3):  # the Rust engine counts for itself
            for limit, expected in ((-10**6, 1), *(() if RUST else ((0, 3), (-1, 2), (-2, 1), (-9, 1)))):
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
            timer = threading.Timer(0.3, gate.open.set)
            timer.start()
            self.addCleanup(timer.join)
            self.addCleanup(timer.cancel)
            self.gams(head + "m.solveLink = 3; Solve m using lp max z; execute_loadhandle m;", solve_callback=gate)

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
            self.assertEqual(self.runtime.grid._threads, [])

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
        ctx = self.gams(many.replace("p1*p9", "p1").replace("m.solveLink", "option lp = nosuch; m.solveLink"))
        self.assertIn("m (handle 1: ", ctx.log[-1])  # with the error
        self.fails("Aborted", many + "abort 'now';", EvaluationError)
        started = time.monotonic()  # solves that have not started are given up
        gate = Gate()
        timer = threading.Timer(0.2, gate.open.set)
        timer.start()
        self.addCleanup(timer.join)
        self.addCleanup(timer.cancel)
        with self.assertRaisesRegex(EvaluationError, "Aborted"):
            self.gams("option threadsAsync = 1;" + many + "abort 'now';", solve_callback=gate)
        self.assertLess(time.monotonic() - started, 5.0)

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
                                   ("nodLim = -5", "non-negative"), ("number = 1.5", "finite integer")):
            with self.subTest(attribute=attribute):
                self.fails(message, f"{head}m.{attribute};", EvaluationError)

    def test_attributes_before_a_solve(self):
        ctx = self.gams(f"Scalars cap / 1 /, a, b, q, d, e, f, g, i, j, k, l; {LP}"
                        "a = m.solveLink; b = m.solPrint; q = m.bRatio; option threads = 3, resLim = 50, solPrint = silent, integer2 = 8;\n"
                        "d = m.threads; m.threads = 2; e = m.threads; m.threads = na; f = m.threads; g = m.solPrint; i = m.integer2;\n"
                        "m.resLim = 9; j = m.resLim; m.solPrint = %solPrint.silent%; k = m.solPrint; l = %solveOpt.merge% + %solPrint.quiet%;")
        self.assertEqual(self.scalars(ctx, *"abqdefgijkl"), [2.0, 1.0, 0.25, 3.0, 2.0, 3.0, 2.0, 8.0, 9.0, 2.0, 3.0])

    def test_every_attribute_can_be_read(self):
        words = "option solveOpt = merge, solPrint = off, sysOut = on, intVarUp = 0;\n"
        read = "".join(f"r = m.{name};\n" for name in (*MODEL_NUMBERS, *MODEL_RESULT_ATTRS, "solveOpt"))
        self.gams(f"Scalars cap / 1 /, r; {LP}{words}{read}Solve m using lp max z;\n{read}")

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
                # the built-in search gets 1 second to confirm the result, which a busy computer may not give it
                with mock.patch.object(duality, "BRIEF", 60.0):
                    ctx = self.gams(self.KNAPSACK + "option optCr = 0, optCa = 0; m.number = 4; Solve m using mip max z;\n" + read,
                                    forced_solver=solver)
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
                self.assertEqual(self.gams(f"Scalar cap / 1 /; {LP} Solve m using lp max z;", forced_solver="highs").solves[0].result.nodes, 0)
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
    """At run time data are merged unless the program says otherwise, at compile time $onMulti decides."""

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


class ConnectCase(Case):
    """Runs instructions at compile time and at run time, as a block and through ConnectDatabase in Python."""

    def write(self, name, text):
        (self.dir / name).write_text(text, encoding="utf-8")

    def read(self, name):
        return (self.dir / name).read_text(encoding="utf-8")

    def python(self, instructions):
        return ("Python:\nfrom gams.connect import ConnectDatabase\n"
                f"ConnectDatabase('', gams).execute({parse_yaml(instructions)!r})\n")

    def gdx(self, instructions, head="", **options):
        """The symbols after the instructions, read back from a GDX file."""
        self.gams(f"{head}\nembeddedCode Connect:\n{instructions}\n- GDXWriter:\n    file: out.gdx\nendEmbeddedCode\n", **options)
        with GdxFile(str(self.dir / "out.gdx")) as file:
            return {s.name: file.load(s.name) for s in file.symbols.values()}

    def csv(self, text, options, head=""):
        self.write("in.csv", text)
        return self.gdx(f"- CSVReader: {{file: in.csv, name: p, {options}}}", head)["p"]

    def refused(self, instructions, message, error=OpenGAMSError, head=""):
        self.fails(message, f"{head}\nembeddedCode Connect:\n{instructions}\nendEmbeddedCode\n", error)


class Yaml(unittest.TestCase):
    def test_literal_blocks(self):
        for text, expected in (
            ("- a:\n    code: |\n      if x: # no comment\n        y\n\n      z\n    b: 1", [{"a": {"code": "if x: # no comment\n  y\n\nz\n", "b": 1}}]),
            ("- code: |\n    one\n  b: 2\n- 3", [{"code": "one\n", "b": 2}, 3]),
            ("- |\n  one\n  two\n- x", ["one\ntwo\n", "x"]), ("k: |-\n  one\n\n", {"k": "one"}), ("k: |+\n  one\n\n", {"k": "one\n\n"}),
            ("k: |\nb: 1", {"k": "", "b": 1}), ("k: |\n  ---\n  \ttab\n  a: 'x", {"k": "---\n\ttab\na: 'x\n"}), ("k: 'a |'", {"k": "a |"}),
        ):
            with self.subTest(text=text):
                self.assertEqual(parse_yaml(text), expected)
        self.assertEqual(parse_yaml("a: 1\nk: |\n  x")["k"].line, 2)
        size = 300_000  # each took minutes when the time grew with the square of the length
        start = time.perf_counter()
        for text in ("a" + " " * size + "b", "a" + " " * size + ": 1", "a:" + "\t" * size + "b", "k: |\n  v\n" + "".join(
                f"k{n}: |\n  v\n" for n in range(size // 10))):
            parse_yaml(text)
        for text in ("- " * size + "a", "- " * size + "|"):
            with self.assertRaises(OpenGAMSError):
                parse_yaml(text)
        self.assertLess(time.perf_counter() - start, 20)
        for text in ("k: |2\n  x", "k: >\n  x", "k: |\n    x\n  y", "[" * 5000, "k: " + "1" * 5000, "k: 1.0e999"):
            with self.subTest(text=text), self.assertRaises(OpenGAMSError):
                parse_yaml(text)


class CSV(ConnectCase):
    def test_reader(self):
        nan = "{.nan: "
        for text, options, expected in (
            ("i,j,v\na,b,1.5\nc,d,-2e1\n", "indexColumns: [1, 2], valueColumns: 3", {("a", "b"): 1.5, ("c", "d"): -20.0}),
            # examples of the documentation: a missing column name, substitutions, several header rows
            (",j1,\ni1,1,2\ni2,3,4\n,5,6\n", 'indexColumns: 1, valueColumns: "2:lastCol"',
             {("i1", "j1"): 1.0, ("i1", "Unnamed: 2"): 2.0, ("i2", "j1"): 3.0, ("i2", "Unnamed: 2"): 4.0}),
            ("i1,j1,2.5\ni1,,1.7\ni2,j1,1.8\ni2,,1.4\n", "header: false, indexColumns: [1, 2], valueColumns: 3", {("i1", "j1"): 2.5, ("i2", "j1"): 1.8}),
            ("i1,j1,2.5\ni1,,1.7\n", "header: false, indexColumns: [1, 2], valueColumns: 3, indexSubstitutions: " + nan + "j2}",
             {("i1", "j1"): 2.5, ("i1", "j2"): 1.7}),
            ("i1,j1,\ni1,j2,1.7\n", "header: false, indexColumns: [1, 2], valueColumns: 3, valueSubstitutions: " + nan + "EPS}",
             {("i1", "j1"): EPS, ("i1", "j2"): 1.7}),
            ("j,,j1,j1,j2\nk,,k1,k2,k1\nh,i,,,\nh1,i1,1,2,\nh1,i2,,,5\n", "header: [1, 2], indexColumns: [1, 2]",
             {("h1", "i1", "j1", "k1"): 1.0, ("h1", "i1", "j1", "k2"): 2.0, ("h1", "i2", "j2", "k1"): 5.0}),
            ("j,,j1\nk,,k1\nh1,i1,1\n", "header: [1, 2], indexColumns: [1, 2]", {("h1", "i1", "j1", "k1"): 1.0}),
            ("i,v\na,1\n", "indexColumns: [i], valueColumns: [v]", {("a",): 1.0}),
            ("i,v,w\na,1,2\n", 'indexColumns: 1, valueColumns: "2, 3", autoColumn: c', {("a", "c1"): 1.0, ("a", "c2"): 2.0}),
            ("a,1\na,2\n", "header: false, autoRow: r, indexColumns: 1, valueColumns: 2", {("r1", "a"): 1.0, ("r2", "a"): 2.0}),
            ("x,y\na,1\n", "names: [i, v], header: true, indexColumns: [i], valueColumns: [v], stack: true", {("a", "v"): 1.0}),
            ("a;1.234,5\n", 'header: false, fieldSeparator: ";", decimalSeparator: ",", thousandsSeparator: ".", indexColumns: 1, valueColumns: 2',
             {("a",): 1234.5}),
            ("a;1.234.567,5e-1\nb;-12.345\nc;1234,5\nd;,5\n", 'header: false, fieldSeparator: ";", decimalSeparator: ",", thousandsSeparator: ".", '
             "indexColumns: 1, valueColumns: 2", {("a",): 123456.75, ("b",): -12345.0, ("c",): 1234.5, ("d",): 0.5}),
            ("a;1 234\n", "header: false, fieldSeparator: ';', thousandsSeparator: ' ', indexColumns: 1, valueColumns: 2", {("a",): 1234.0}),
            ("a\t7\n", r'header: false, fieldSeparator: "\t", indexColumns: 1, valueColumns: 2', {("a",): 7.0}),
            ("# note\n\ni,v\na,1\n", "skipRows: 1, indexColumns: 1, valueColumns: 2", {("a",): 1.0}),
            ("i,v\nbad,0\na,1\n", "skipRows: [2], indexColumns: 1, valueColumns: 2", {("a",): 1.0}),
            ('i,v\n"a,b",1\n"say ""x""",2\n', "indexColumns: 1, valueColumns: 2", {("a,b",): 1.0, ('say "x"',): 2.0}),
            ("i,v\na,EPS\nb,-999\nc,3\n", "indexColumns: 1, valueColumns: 2, valueSubstitutions: {EPS: EPS, -999: .nan}", {("a",): EPS, ("c",): 3.0}),
            ("i,v\na\nb,2\n", "indexColumns: 1, valueColumns: 2", {("b",): 2.0}),
            ("v\n4\n", "valueColumns: 1", {(): 4.0}),
        ):
            with self.subTest(text=text, options=options):
                got = self.csv(text, options).records
                self.assertEqual({k: (v, is_eps(v)) for k, v in got.items()}, {k: (v, is_eps(v)) for k, v in expected.items()})

    def test_sets(self):
        for text, options, expected in (
            ("i1,text1\ni2,\ni3,text3\n", "valueColumns: 2", {("i1",): "text1", ("i3",): "text3"}),
            ("i1,text1\ni2,\n", "valueColumns: 2, valueSubstitutions: {.nan: ''}", {("i1",): "text1", ("i2",): ""}),
            ("i1,x\ni2,y\n", "", {("i1",): "", ("i2",): ""}),
        ):
            with self.subTest(text=text, options=options):
                self.assertEqual(self.csv(text, f"type: set, header: false, indexColumns: 1, {options}").records, expected)
        matrix = ",j1,j2,j3\ni1,Y,Y,Y\ni2,Y,Y,N\ni3,0,Y,Y\n"
        got = self.csv(matrix, "type: set, indexColumns: 1, valueColumns: '2:lastCol', valueSubstitutions: {'N': .nan, '0': .nan}")
        self.assertEqual((got.kind, len(got.records), ("i2", "j3") in got.records, ("i3", "j1") in got.records), ("set", 7, False, False))

    def test_reader_refuses(self):
        for text, options, message in (
            ("i,v\na,x\n", "indexColumns: 1, valueColumns: 2", "line 2: 'x' is not a finite number"),
            ("i,v\na,1\nb,inf\n", "indexColumns: 1, valueColumns: 2", "line 3: 'inf' is not a finite"),
            ("i,v\na,1e999\n", "indexColumns: 1, valueColumns: 2", "not a finite"), ("i,v\na,1_000\n", "indexColumns: 1, valueColumns: 2", "not a finite"),
            ("i,v\na,1\nA,2\n", "indexColumns: 1, valueColumns: 2", r"line 3: record \(A\) occurs twice"),
            ("i,v\na,1,2\n", "indexColumns: 1, valueColumns: 2", "line 2: 3 fields instead of 2"),
            ("i,v\na,1\n", "indexColumns: 1, valueColumns: 3", "no column '3'; the file has 2"),
            ("i,v\na,1\n", "indexColumns: 0, valueColumns: 2", "no column"), ("i,v\na,1\n", "indexColumns: [k], valueColumns: 2", "no column 'k'"),
            ("i,v\na,1\n", "indexColumns: 1", "valueColumns is required"), ("i,v\na,1\n", "indexColumns: 1, valueColumns: 1", "both"),
            ("a,1,2\n", "header: false, indexColumns: 1, valueColumns: '2:3'", "need a header"),
            ("i,v,w\na,1,2\n", "indexColumns: 1, valueColumns: '2:3', stack: false", "need stack"),
            ("", "indexColumns: 1, valueColumns: 2", "holds no data"), ('i,v\n"a,1\n', "indexColumns: 1, valueColumns: 2", "line 2"),
            ("i,j,j\na,1,2\n", "indexColumns: 1, valueColumns: '2:3'", "occurs twice"),
            ("i,v\na,1\n", "header: maybe, indexColumns: 1, valueColumns: 2", "invalid value 'maybe'"),
            ("i,v\na,1\n", "header: [5], indexColumns: 1", "header must list rows"),
            (f"i,v\n{'x' * 64},1\n", "indexColumns: 1, valueColumns: 2", "cannot be a label"),
            ('i,v\n"a\nb",1\n', "indexColumns: 1, valueColumns: 2", "cannot be a label"),
        ):
            with self.subTest(text=text, options=options):
                self.write("in.csv", text)
                self.refused(f"- CSVReader: {{file: in.csv, name: p, {options}}}", message)
        with self.assertLogs("opengams", "WARNING") as logged:
            self.assertEqual(self.csv("i,v\na,NA\nb,1\n", "indexColumns: 1, valueColumns: 2").records, {("b",): 1.0})
        self.assertIn("in.csv: cells with NA count as blank", logged.output[0])
        self.refused("- GAMSReader: {symbols: [{name: p}]}\n- CSVWriter: {name: p, file: out.csv}", "acronyms .*out.csv",
                     head="Acronym red; Parameter p(*) / a red /;")
        ctx = self.gams("Acronym red; Parameter p(*) / a red, b 5, c 0.5 /, q(*);\nembeddedCode Connect:\n- GAMSReader: {symbols: [{name: p}]}\n"
                        "- Filter: {name: p, newName: q, valueFilters: [{rule: 'x > 1'}]}\n- GAMSWriter: {symbols: [{name: q}]}\nendEmbeddedCode\n")
        self.assertEqual(self.values(ctx, "q"), {("a",): 1e301, ("b",): 5.0})
        (self.dir / "in.csv").write_bytes(b"i,v\n\xe9,1\n")
        self.refused("- CSVReader: {file: in.csv, name: p, indexColumns: 1, valueColumns: 2}", "in.csv failed: UnicodeDecodeError")
        self.refused("- CSVReader: {file: none.csv, name: p, valueColumns: 1}", "file not found: none.csv")
        for option in ("readCSVArguments: {sep: x}", "nosuch: 1", "quoting: 2", r"fieldSeparator: '\t'"):
            with self.subTest(option=option):
                self.refused(f"- CSVReader: {{file: in.csv, name: p, valueColumns: 2, {option}}}", "", NotSupportedError)

    def test_separators_never_change_a_magnitude(self):
        german = "decimalSeparator: ',', thousandsSeparator: '.'"
        for value, options in (
            *((value, german) for value in ("1.25", "0.125", "1.2345", "1234.567", "1.234.56", ".123", "1..234", "1.234e1.000", "1,234.567", "12.", "1.234.")),
            ("1.5", "decimalSeparator: ','"), ("1,234", ""), ("1 23", "thousandsSeparator: ' '"),
        ):
            with self.subTest(value=value, options=options):
                self.write("in.csv", f"i;v\na;{value}\n")
                self.refused(f"- CSVReader: {{file: in.csv, name: p, fieldSeparator: ';', indexColumns: 1, valueColumns: 2, {options}}}",
                             "line 2: .* is not a finite number with these separators")
        self.write("in.csv", "i;v\na;1e-3\n")
        for options, message in (
            ("thousandsSeparator: '.'", "must differ"), ("thousandsSeparator: ';'", "must differ"), ("decimalSeparator: ';'", "must differ"),
            *((f"{name}Separator: '{mark}'", "which numbers contain") for name in ("thousands", "decimal") for mark in "-+eE07"),
            *((f"{name}Separator: '{mark}'", "must be one character") for name in ("thousands", "decimal", "field") for mark in ("", "..")),
        ):
            with self.subTest(options=options):
                self.refused("- CSVReader:\n    file: in.csv\n    name: p\n    indexColumns: 1\n    valueColumns: 2\n" + "".join(
                    f"    {line}\n" for line in (*(["fieldSeparator: ';'"] if "field" not in options else []), options)), message)
        self.refused("- GAMSReader:\n- CSVWriter: {file: out.csv, name: p, decimalSeparator: '5'}", "which numbers contain", head=self.HEAD)

    HEAD = "Set i / a 'text, one', b /, j / x, y /; Parameter p(i,j) / a.x 1.5, a.y eps, b.x inf /, s / 7 /; Variable v(i);"

    def test_writer(self):
        for options, expected in (
            ("name: p", "i,j,value\na,x,1.5\na,y,EPS\nb,x,INF\n"), ("name: p, unstack: true", "i,x,y\na,1.5,EPS\nb,INF,\n"),
            ("name: p, unstack: [1]", "j,a,b\nx,1.5,INF\ny,EPS,\n"), ("name: p, header: false, decimalSeparator: ',', fieldSeparator: ';'",
                                                                     "a;x;1,5\na;y;EPS\nb;x;INF\n"),
            ("name: p, quoting: 2, valueSubstitutions: {EPS: 0, INF: big}", '"i","j","value"\n"a","x",1.5\n"a","y",0\n"b","x","big"\n'),
            ("name: p, quoting: 1", '"i","j","value"\n"a","x","1.5"\n"a","y","EPS"\n"b","x","INF"\n'),
            ("name: i", 'uni,element_text\na,"text, one"\nb,\n'), ("name: i, skipText: true, setHeader: labels", "labels\na\nb\n"),
            ("name: s", "value\n7.0\n"),
        ):
            with self.subTest(options=options):
                self.gams(f"{self.HEAD}\nembeddedCode Connect:\n- GAMSReader:\n- CSVWriter: {{file: out.csv, {options}}}\nendEmbeddedCode\n")
                self.assertEqual(self.read("out.csv"), expected)
        for options, message in (("name: v", "with a Projection"), ("name: q", "q is not in the Connect database"), ("name: i, quoting: 3", "escape"),
                                 ("name: i, unstack: true", "unstack does not fit"), ("name: p, unstack: [3]", "unstack does not fit"),
                                 ("name: p, unstack: [1, 2]", "only one dimension"), ("name: p, toCSVArguments: {a: 1}", "toCSVArguments is not supported"),
                                 ("name: p, quoting: 4", "quoting must be")):
            with self.subTest(options=options):
                self.refused(f"- GAMSReader:\n- CSVWriter: {{file: out.csv, {options}}}", message, head=self.HEAD)
                self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["out.csv"])  # no half-written file


class Transformations(ConnectCase):
    HEAD = ("Set i / i1 'one', i2 /, j / j1, j2 /, map / i1 'Oslo', j2 'Rome' /; Parameter p(i,j) / i1.j1 1, i1.j2 2, i2.j1 3, i2.j2 4 /,"
            " s1 / 10 /, s2 / 11 /, zero; Variable v; v.l = 5; Variable x(i,j); x.l(i,j) = p(i,j); x.up('i1','j1') = 9;\n")

    def after(self, instructions, head=None):
        return self.gdx("- GAMSReader:\n" + instructions, self.HEAD if head is None else head)

    def test_projection(self):
        inf = math.inf
        for options, name, kind, expected in (
            ("name: 'p(i,j)', newName: q(i), aggregationMethod: sum", "q", "par", {("i1",): 3.0, ("i2",): 7.0}),
            ("name: 'p(a,b)', newName: 'q(b,a)'", "q", "par", {("j1", "i1"): 1.0, ("j2", "i1"): 2.0, ("j1", "i2"): 3.0, ("j2", "i2"): 4.0}),
            ("name: 'p(i,j)', newName: 'q(i,j,i)'", "q", "par", {(a, b, a): v for (a, b), v in
                                                                 {("i1", "j1"): 1.0, ("i1", "j2"): 2.0, ("i2", "j1"): 3.0, ("i2", "j2"): 4.0}.items()}),
            ("name: 'x.l(i,j)', newName: 'q(i,j)'", "q", "par", {("i1", "j1"): 1.0, ("i1", "j2"): 2.0, ("i2", "j1"): 3.0, ("i2", "j2"): 4.0}),
            ("name: 'x.all(i,j)', newName: q(i), aggregationMethod: last", "q", "par",
             {(i, f): v for i, level in (("i1", 2.0), ("i2", 4.0)) for f, v in
              dict(level=level, marginal=0.0, lower=-inf, upper=inf, scale=1.0).items()}),
            ("name: 'x.[up](i,j)', newName: q(i), aggregationMethod: min", "q", "par", {("i1", "upper"): 9.0, ("i2", "upper"): inf}),
            ("name: 'p(i,j)', newName: 'q(i,j)', asSet: true, text: 'from {i} to {j}: {element_text}'", "q", "set",
             {("i1", "j1"): "from i1 to j1: 1.0", ("i1", "j2"): "from i1 to j2: 2.0", ("i2", "j1"): "from i2 to j1: 3.0",
              ("i2", "j2"): "from i2 to j2: 4.0"}),
            ("name: 'p(i,j)', newName: q(j), asSet: true", "q", "set", {("j1",): "", ("j2",): ""}),
            ("name: i(k), newName: 'q(k,k)'", "q", "set", {("i1", "i1"): "one", ("i2", "i2"): ""}),
            ("name: i(k), newName: q(k), asParameter: true", "q", "par", {("i1",): 1.0, ("i2",): 1.0}),
            ("name: [s1, s2, zero], newName: q", "q", "par", {("s1",): 10.0, ("s2",): 11.0, ("zero",): 0.0}),
            ("name: [s1, s2, zero], newName: q(k), asSet: true", "q", "set", {("s1",): "", ("s2",): ""}),
            ("name: [s1, s2], newName: q(k), asSet: true, text: '{k} is {element_text}'", "q", "set", {("s1",): "s1 is 10.0", ("s2",): "s2 is 11.0"}),
            ("name: [s1, s2], newName: q, asParameter: true, aggregationMethod: sum", "q", "par", {("s1",): 10.0, ("s2",): 11.0}),
            ("name: [v], newName: q(k)", "q", "var", {("v",): (5.0, 0.0, -inf, inf, 1.0)}),
            ("name: [v], newName: q(k), asSet: true", "q", "set", {("v",): ""}),
            ("name: 'p(i,j)', newName: q, aggregationMethod: max", "q", "par", {(): 4.0}),
        ):
            with self.subTest(options=options):
                got = self.after(f"- Projection: {{{options}}}")[name]
                self.assertEqual((got.kind, got.records), (kind, expected))
        for method, expected in (("max", 4), ("min", 1), ("mean", 2.5), ("median", 2.5), ("prod", 24), ("sum", 10), ("nunique", 4), ("first", 1),
                                 ("last", 4), ("std", math.sqrt(5 / 3)), ("sem", math.sqrt(5 / 12))):
            with self.subTest(method=method):
                got = self.after(f"- Projection: {{name: 'p(i,j)', newName: q, aggregationMethod: {method}}}")["q"].records
                self.assertAlmostEqual(got[()], expected, places=12)
        kept = self.after("- Projection: {name: 'x(i,j)', newName: 'y(j,i)'}")["y"]
        self.assertEqual((kept.kind, kept.subtype, kept.records[("j1", "i1")]), ("var", "free", (1.0, 0.0, -inf, 9.0, 1.0)))
        head = "Set i / a, b /; Parameter p(i,i) / a.a eps, a.b eps, b.a na, b.b 1 /;"
        got = self.after("- Projection: {name: 'p(i,j)', newName: q(i), aggregationMethod: sum}", head)["q"].records
        self.assertTrue(is_eps(got[("a",)]) and is_na(got[("b",)]))

    def test_projection_refuses(self):
        for options, message in (
            ("name: 'p(i,j)', newName: q(i)", "2 records become"), ("name: p(i), newName: q(i)", "needs 2 different indices"),
            ("name: 'p(i,i)', newName: q(i)", "different indices"), ("name: 'p(i,j)', newName: q(k)", "index 'k' does not occur"),
            ("name: 'p.l(i,j)', newName: 'q(i,j)'", "no variable or equation"), ("name: 'x.zz(i,j)', newName: 'q(i,j)'", "unknown suffix"),
            ("name: 'x(i,j)', newName: 'q(i,j)', asParameter: true", "name a suffix"), ("name: 'x(i,j)', newName: q(i), aggregationMethod: sum", "only for parameters"),
            ("name: 'p(i,j)', newName: 'p(j,i)'", "already exists"), ("name: 'p(i,j)', newName: q, aggregationMethod: mode", "aggregationMethod must be one of"),
            ("name: [s1, i], newName: q", "scalars of the same type"), ("name: [s1, s2], newName: 'q(i,j)'", "one index, not 2"),
            ("name: [s1, s2], newName: q()", "one index, not 0"), ("name: [s1, s2], newName: q, text: x", "text is only for sets"),
            ("name: [s1, s1], newName: q", "occurs twice"), ("name: [v], newName: q, asParameter: true", "name a suffix"),
            ("name: [v], newName: q, aggregationMethod: sum", "only for parameters"), ("name: [s1], newName: q, asSet: true, asParameter: true", "exclude"),
            ("name: [s1], newName: q(k), asSet: true, text: '{j}'", "refers to {j}"), ("name: i(i), newName: q(i), text: '{k}'", "refers to {k}"),
            ("name: [zero], newName: q(i), asSet: true, text: '{j}'", "refers to {j}"),  # a zero gives no record, but the text is still wrong
            ("name: [zero], newName: q(i), asSet: true, text: '{i} {element_text} {j}'", "refers to {j}"),
            ("name: 'p(i,j)', newName: q, asSet: true", "a set needs an index"), ("name: 'nosuch(i)', newName: q(i)", "nosuch is not in"),
        ):
            with self.subTest(options=options):
                self.refused(f"- GAMSReader:\n- Projection: {{{options}}}", message, head=self.HEAD)
        self.refused("- GAMSReader:\n- Projection: {name: 'p(i,j)', newName: 'q(i,j)', nosuch: 1}", "option nosuch", NotSupportedError, self.HEAD)
        for symbols, options in (("Set i / a /; Parameter p(i) / a 0 /;", "asSet: true, "), ("Set i / a /, p(i) / /;", "")):  # p has no records
            self.refused(f"- GAMSReader:\n- Projection: {{name: p(i), newName: q(i), {options}text: '{{k}}'}}", "refers to {k}", head=symbols)
        self.refused("- GAMSReader:\n- Projection: {name: p(i), newName: q, aggregationMethod: sum}", "sum is undefined",
                     head="Set i / a, b /; Parameter p(i) / a inf, b -inf /;")

    def test_filter(self):
        for options, expected in (
            ("labelFilters: [{dimension: 1, keep: [i1]}, {dimension: 2, reject: [j2]}]", [1.0]), ("valueFilters: [{rule: x<2.5}]", [1.0, 2.0]),
            ("valueFilters: [{rule: '((v<=1) & (v>=0)) | (v>3)', ruleIdentifier: v}]", [1.0, 4.0]), ("valueFilters: [{rule: '~(x*2 == 4)'}]", [1.0, 3.0, 4.0]),
            ("labelFilters: [{regex: '.1'}]", [1.0]), ("labelFilters: [{dimension: 2, regex: j}]", []), ("labelFilters: [{dimension: 1, keep: [I1]}]", []),
            ("labelFilters: [{dimension: 1, keep: [i2]}], valueFilters: [{rule: x!=3}]", [4.0]),
        ):
            with self.subTest(options=options):
                got = self.after(f"- Filter: {{name: p, newName: q, {options}}}")
                self.assertEqual((sorted(got["q"].records.values()), len(got["p"].records)), (expected, 4))
        self.assertEqual(len(self.after("- Filter: {name: p, valueFilters: [{rule: x>3}]}")["p"].records), 1)  # in place
        got = self.after("- Filter: {name: x, valueFilters: [{attribute: upper, rejectSpecialValues: INF}, {attribute: level, rule: x>0}]}")["x"]
        self.assertEqual(list(got.records), [("i1", "j1")])
        head = "$onUNDF\nSet i / a, b, c, d, e, f /; Parameter p(i) / a eps, b na, c undf, d inf, e -inf, f 1 /;"
        for special, left in (("EPS", "bcdef"), ("[NA, UNDEF]", "adef"), ("['+INF', -INF]", "abcf"), ("[EPS, NA, UNDEF, INF, -INF]", "f")):
            with self.subTest(special=special):
                got = self.after(f"- Filter: {{name: p, valueFilters: [{{rejectSpecialValues: {special}}}]}}", head)["p"].records
                self.assertEqual("".join(key[0] for key in got), left)

    def test_filter_refuses(self):
        for options, message, error in (
            ("labelFilters: [{keep: [a], regex: b}]", "one of keep, reject and regex", OpenGAMSError), ("labelFilters: [{dimension: 1}]", "one of keep", OpenGAMSError),
            ("labelFilters: [{dimension: 3, keep: [a]}]", "no dimension 3", OpenGAMSError), ("labelFilters: [{regex: '('}]", "Filter failed", OpenGAMSError),
            ("valueFilters: [{rule: 'x > 1 & x < 3'}]", "in parentheses", NotSupportedError), ("valueFilters: [{rule: '__import__(\"os\")'}]", "may only", NotSupportedError),
            ("valueFilters: [{rule: 0 < x < 1}]", "may only", NotSupportedError), ("valueFilters: [{rule: x}]", "may only", NotSupportedError),
            ("valueFilters: [{rule: x.abs() > 1}]", "may only", NotSupportedError), ("valueFilters: [{rule: x >}]", "rule", OpenGAMSError),
            ("valueFilters: [{rejectSpecialValues: ZERO}]", "'ZERO' is not one of", OpenGAMSError), ("valueFilters: [{attribute: level}]", "attribute must be", OpenGAMSError),
            ("valueFilters: [{nosuch: 1}]", "option nosuch", NotSupportedError), ("rows: 1", "option rows", NotSupportedError),
        ):
            with self.subTest(options=options):
                self.refused(f"- GAMSReader:\n- Filter: {{name: p, {options}}}", message, error, self.HEAD)
        self.refused("- GAMSReader:\n- Filter: {name: i, valueFilters: [{rule: x>1}]}", "a set has no values", head=self.HEAD)

    def test_labels(self):
        # the example of the documentation
        head = ("Set i / seattle, san-diego /, j / new-york, chicago, topeka /, map / chicago 'Berlin', san-diego 'Oslo' /;\n"
                "Parameter d(i,j) / seattle.new-york 2.5, seattle.chicago 1.7, san-diego.topeka 1.4 /;")
        got = self.after("- LabelManipulator: {map: {setName: map}}\n- LabelManipulator: {case: {rule: upper}}\n"
                         "- LabelManipulator:\n    symbols: [{name: d}]\n    code: {rule: \"x.split('-')[-1]\"}\n"
                         "- LabelManipulator:\n    symbols: [{name: d}]\n    dimension: 1\n    regex: {pattern: '[^O]$', replace: '\\g<0>X'}", head)
        self.assertEqual(got["d"].records, {("SEATTLEX", "YORK"): 2.5, ("SEATTLEX", "BERLIN"): 1.7, ("OSLO", "TOPEKA"): 1.4})
        self.assertEqual((list(got["i"].records), list(got["j"].records)), ([("SEATTLE",), ("OSLO",)], [("NEW-YORK",), ("BERLIN",), ("TOPEKA",)]))
        for options, expected in (
            ("symbols: [{name: p, newName: q, dimension: [2]}], prefix: x_", {("i1", "x_j1"), ("i1", "x_j2"), ("i2", "x_j1"), ("i2", "x_j2")}),
            ("symbols: [{name: p, newName: q}], suffix: _s", {("i1_s", "j1_s"), ("i1_s", "j2_s"), ("i2_s", "j1_s"), ("i2_s", "j2_s")}),
        ):
            with self.subTest(options=options):
                got = self.after(f"- LabelManipulator: {{{options}}}")
                self.assertEqual((set(got["q"].records), len(got["p"].records)), (expected, 4))
        got = self.after("- LabelManipulator: {case: {rule: capitalize}}")
        self.assertEqual(list(got["p"].records), [("I1", "J1"), ("I1", "J2"), ("I2", "J1"), ("I2", "J2")])
        got = self.after("- LabelManipulator: {symbols: [{name: i}], regex: {pattern: '1', replace: one, outputSet: done}}")
        self.assertEqual((got["i"].records, got["done"].records), ({("ione",): "one", ("i2",): ""}, {("i1",): "ione"}))
        got = self.after("- LabelManipulator: {symbols: [{name: q}], map: {setName: map, invert: true}}", "Set q / Oslo, x /, map / i1 'Oslo' /;")
        self.assertEqual(list(got["q"].records), [("i1",), ("x",)])

    def test_labels_refuse(self):
        for options, message, error in (
            ("case: {rule: title}", "lower, upper or capitalize", NotSupportedError), ("prefix: a, suffix: b", "one of case", OpenGAMSError),
            ("symbols: all", "one of case", OpenGAMSError), ("rule: upper", "option rule", NotSupportedError), ("replace: x", "option replace", NotSupportedError),
            ("code: {rule: len(x)}", "is not text", OpenGAMSError), ("code: {rule: x.nosuch}", "code failed for", OpenGAMSError),
            ("code: {rule: '1 +'}", "LabelManipulator failed", OpenGAMSError), ("code: {rule: 'x[0]'}, symbols: [{name: i}]", "occurs twice", OpenGAMSError),
            ("map: {setName: p}", "not a one-dimensional set", OpenGAMSError), ("prefix: a, symbols: [{name: p, dimension: 3}]", "no dimension 3", OpenGAMSError),
            ("case: {rule: upper, nosuch: 1}", "option nosuch", NotSupportedError),
        ):
            with self.subTest(options=options):
                self.refused(f"- GAMSReader:\n- LabelManipulator: {{{options}}}", message, error, self.HEAD)


class Pipelines(ConnectCase):
    def test_gdx_files(self):
        head = "Set i 'labels' / a 'x', b /; Alias (i, ii); Parameter p(ii) / a 1, b eps /; Positive Variable x(i); x.l('a') = 3; x.up('a') = 9; Equation e(i);"
        got = self.gdx("- GAMSReader:", head)
        self.assertEqual({n: (s.kind, s.records) for n, s in got.items() if n in ("i", "ii", "p", "x")}, {
            "i": ("set", {("a",): "x", ("b",): ""}), "ii": ("set", {("a",): "x", ("b",): ""}), "p": ("par", {("a",): 1.0, ("b",): EPS}),
            "x": ("var", {("a",): (3.0, 0.0, 0.0, 9.0, 1.0)})})
        self.assertTrue(is_eps(got["p"].records[("b",)]))
        for options, names in (("symbols: [{name: P, newName: q}, {name: x}]", {"q", "x"}), ("readAll: true", set(got)), ("", set(got))):
            with self.subTest(options=options):
                (self.dir / "in.gdx").write_bytes((self.dir / "out.gdx").read_bytes()) if options.startswith("symbols") else None
                self.assertEqual(set(self.gdx(f"- GDXReader: {{file: in, {options}}}")), names)
        for agent, message in (("GDXReader: {file: none.gdx}", "file not found: none.gdx"), ("GDXReader: {file: in.gdx, symbols: [{name: q}]}", "q is not in"),
                               ("GDXReader: {file: in.gdx, readAll: false}", "symbols is missing"), ("GDXReader: {file: in.gdx, symbols: []}", "either readAll"),
                               ("GDXWriter: {file: new.gdx, symbols: [{name: q}]}", "q is not in"), ("GDXWriter: {file: no/such/new.gdx}", "cannot write"),
                               ("GDXWriter: {file: new.gdx, duplicateRecords: none}", "duplicateRecords")):
            with self.subTest(agent=agent):
                self.refused(f"- {agent}", message)
        self.refused("- GDXReader: {file: in.gdx, nosuch: 1}", "option nosuch", NotSupportedError)
        self.assertFalse((self.dir / "new.gdx").exists())
        self.write("bad.gdx", "text")
        self.refused("- GDXReader: {file: bad.gdx}", "neither a GDX")

    def test_read_all_with_universe_alias(self):
        import os
        from unittest.mock import patch

        head = "set i /a/; alias(*,u); alias(u,v); scalar r /1/;"
        for env in ({}, {"OPENGAMS_BACKEND": "python"}):
            with self.subTest(env=env), patch.dict(os.environ, env):
                got = self.gdx("- GAMSReader: {readAll: true}", head)
                self.assertEqual(got["i"].records, {("a",): ""})
                self.assertEqual(got["r"].records, {(): 1.0})

    PIPELINE = """- CSVReader:
    file: in.csv
    name: raw
    indexColumns: [1, 2]
    valueColumns: "3:lastCol"
- Filter:
    name: raw
    labelFilters:
      - {dimension: 1, reject: [skip]}
    valueFilters:
      - rule: x>0
- LabelManipulator:
    case: {rule: lower}
- Projection:
    name: raw(i,j,t)
    newName: p(t,i)
    aggregationMethod: sum
- Projection: {name: 'raw(i,j,t)', newName: i(i), asSet: true}
- GAMSWriter:
    symbols:
      - name: i
      - name: p
- CSVWriter: {file: out.csv, name: p, unstack: true}
"""

    def test_from_csv_to_a_solve(self):
        self.write("in.csv", "I,J,2020,2030\nA,x,1,2\nA,y,3,4\nB,x,5,-1\nskip,x,9,9\n")
        head = "Set i, t / 2020, 2030 /; Parameter p(t,i);\n"
        for code in (f"embeddedCode Connect:\n{self.PIPELINE}endEmbeddedCode\n", f"$onEmbeddedCode Connect:\n{self.PIPELINE}$offEmbeddedCode i p\n",
                     f"embeddedCode {self.python(self.PIPELINE)}endEmbeddedCode i p\n"):
            with self.subTest(code=code[:30]):
                ctx = self.gams(head + code + "Variables x(i), z; Equations e(i), o; e(i).. x(i) =e= sum(t, p(t,i)); o.. z =e= sum(i, x(i));"
                                "Model m / all /; m.solveLink = 7; Solve m using lp min z;")
                self.assertEqual(self.values(ctx, "p"), {("2020", "a"): 4.0, ("2030", "a"): 6.0, ("2020", "b"): 5.0})
                self.assertEqual(ctx.vars["z"].level[()], 15.0)
                self.assertEqual(self.read("out.csv"), "level_2,a,b\n2020,4.0,5.0\n2030,6.0,\n")
        self.fails("--allow-exec", head + f"embeddedCode Connect:\n{self.PIPELINE}endEmbeddedCode\n", allow_exec=False)

    def test_python_code(self):
        ctx = self.gams("""
Set i / 1, 2, 3 /, i_mod(*); Parameter p(i) / 1 1.5, 2 2.5 /, q(*), r(i); Variable x; x.l = 4;
embeddedCode Connect:
- GAMSReader:
    symbols: all
- PythonCode:
    code: |
      # a comment, and a blank line

      rows = connect.container["p"].records
      rows = list(rows.itertuples(index=False, name=None)) if hasattr(rows, "itertuples") else rows
      print("p has", len(rows), "records;", gams.db["x"].first_record().level)
      connect.container.addSet("i_mod", ["*"], records=["i" + row[0] for row in rows])
      for name in ["q"]:
          instructions.append({"Projection": {"name": "p(i)", "newName": name + "2(i)"}})
          instructions.append({"GAMSWriter": {"symbols": [{"name": name + "2", "newName": name}]}})
- GAMSWriter:
    symbols:
      - name: i_mod
endEmbeddedCode
""")
        self.assertEqual(ctx.sets["i_mod"].elements, [("i1",), ("i2",)])
        self.assertEqual(self.values(ctx, "q"), {("1",): 1.5, ("2",): 2.5})
        self.assertIn("p has 2 records; 4.0", ctx.log)

    def test_changes_of_records_in_place_count(self):
        code = ("      view = connect.container['p'].records\n"
                "      if hasattr(view, 'iloc'):\n          view['value'] = view['value'] * 2\n"
                "      else:\n          view[:] = [(*row[:-1], row[-1] * 2) for row in view]\n")
        ctx = self.gams("Set i / a, b /; Parameter p(i) / a 1, b 2 /;\nembeddedCode Connect:\n- GAMSReader:\n- PythonCode:\n    code: |\n"
                        f"{code}- GAMSWriter: {{symbols: [{{name: p}}]}}\nendEmbeddedCode\n")
        self.assertEqual(self.values(ctx, "p"), {("a",): 2.0, ("b",): 4.0})

    def test_python_code_that_fails(self):
        head = "Set i / a /; Parameter p(i) / a 1 /;"
        for code, message in (("1/0", "ZeroDivisionError"), ("gams.set('p', [('a', 2.0)])", "use a GAMSWriter"), ("import os; os.environ['OG_X'] = '1'", "OG_X"),
                              ("connect.container.addParameter('p')", "already exists"), ("instructions.append(3)", "must name one agent"),
                              ("import gams.control", "gams.control")):
            with self.subTest(code=code):
                self.refused(f"- GAMSReader:\n- PythonCode:\n    code: {code!r}".replace("\"", "'") if "'" not in code else
                             f"- GAMSReader:\n- PythonCode:\n    code: |\n      {code}", message, head=head)
        with self.assertRaises(EvaluationError) as caught:
            self.gams(f"{head}\nembeddedCode Connect:\n- PythonCode:\n    code: |\n      x = 1\n      x.nosuch\nendEmbeddedCode\n")
        self.assertEqual(caught.exception.line, 6)  # of the failing Python line
        self.assertNotIn("OG_X", os.environ)

    def test_a_block_changes_everything_or_nothing(self):
        self.write("in.csv", "i,v\na,5\nb,x\n")
        head = "Set i / a, b /; Parameter p(i) / a 1 /, q(i) / b 2 /;\n"
        good = "- GAMSReader: {symbols: [{name: p}]}\n- GAMSWriter: {symbols: [{name: p, newName: q}]}\n"
        for bad in ("- CSVReader: {file: in.csv, name: r, indexColumns: 1, valueColumns: 2}", "- SQLReader: {}", "- RawCSVReader: {file: in.csv}",
                    "- Filter: {name: nosuch}", "- PythonCode: {code: 1/0}", "- Filter: {name: p, labelFilters: [{}], valueFilters: [1]}"):
            with self.subTest(bad=bad):
                runtime = GAMSRuntime(base_dir=str(self.dir), allow_exec=True)
                with self.assertRaises(OpenGAMSError):
                    runtime.run_source(f"{head}embeddedCode Connect:\n{good}{bad}\nendEmbeddedCode\n")
                self.assertEqual((self.values(runtime.ctx, "p"), self.values(runtime.ctx, "q")), ({("a",): 1.0}, {("b",): 2.0}))
        # an agent that fails half-way leaves nothing in the database of a program that goes on
        ctx = self.gams(head + "Scalar n;\nembeddedCode Python:\nfrom gams.connect import ConnectDatabase\ndb = ConnectDatabase('', gams)\n"
                        "try:\n    db.execute({'GAMSReader': {'symbols': [{'name': 'p'}, {'name': 'nosuch'}]}})\nexcept Exception as error:\n"
                        "    print(error)\ngams.set('n', len(db.container))\nendEmbeddedCode n\n")
        self.assertEqual(self.scalars(ctx, "n"), [0.0])

    def test_never_without_permission(self):
        blocks = ("- PythonCode: {code: 'open(\"proof\", \"w\")'}", "- CSVWriter: {file: proof, name: i}", "- GDXWriter: {file: proof.gdx}",
                  "- RawExcelWriter: {file: proof.xlsx}", "- LabelManipulator: {code: {rule: x}}")
        for block in blocks:
            for source in (f"Set i / a /;\nembeddedCode Connect:\n{block}\nendEmbeddedCode\n", f"Set i / a /;\n$onEmbeddedCode Connect:\n{block}\n$offEmbeddedCode\n"):
                with self.subTest(source=source):
                    self.fails("--allow-exec", source, allow_exec=False)
                    self.fails("--allow-exec|disabled", source, allow_exec=True, allow_file_io=False)
                    status, data = handle_run_request({"source": source, "allow_exec": True})
                    self.assertEqual(status, 400)
                    self.assertRegex(data["error"], "never available in Studio|disabled")
        self.assertEqual(list(self.dir.iterdir()), [])


class RawExcelCells(ConnectCase):
    """What RawExcelWriter refuses before it opens a workbook."""

    def test_ambiguous_cells(self):
        one = "Set ws(*,*) / S1.Data /;"
        for head, message in (
            (f"{one} Parameter vf(*,*,*) / S1.R1.C1 11, S1.R01.C1 22 /;", r"\(S1, R1, C1\) and \(S1, R01, C1\) are the same cell"),
            (f"{one} Parameter vf(*,*,*) / S1.R1.C1 11, S1.R1.C001 11 /;", "same cell"),
            (f"{one} Set vs(*,*,*) / S1.R2.C1 'a', S1.R02.C1 'b' /;", "same cell"),
            (f"{one} Parameter vf(*,*,*) / S1.R1.C1 11 /; Set vs(*,*,*) / S1.R01.C1 'a' /;", "both a text and a number"),
            ("Set ws(*,*) / S1.Data, S1.Other /; Parameter vf(*,*,*) / S1.R1.C1 1 /;", "one name for sheet 'S1', not 'Data' and 'Other'"),
            ("Set ws(*,*) / S1.Data, S2.DATA /; Parameter vf(*,*,*) / S1.R1.C1 1, S2.R1.C1 2 /;", "same cell"),
        ):
            with self.subTest(head=head):
                self.refused("- GAMSReader:\n- RawExcelWriter: {file: out.xlsx}", message, head=head)
                self.assertEqual(list(self.dir.iterdir()), [])


@unittest.skipUnless(HAS_OPENPYXL, "needs openpyxl")
class RawExcel(ConnectCase):
    @unittest.skipUnless(importlib.util.find_spec("xlrd"), "needs xlrd")
    def test_xls_readers(self):
        for year, serial in [(1900, 45658.5), (1904, 44196.5)]:
            source = Path(__file__).with_name("fixtures") / f"trade{year}.xls"
            target = self.dir / "in.xls"
            target.write_bytes(source.read_bytes())
            got = self.gdx("""- PandasExcelReader:
    file: in.xls
    symbols:
      - {name: p, range: "Prix été!B2:D4"}
- RawExcelReader: {file: in.xls, mergedCells: true}""")
            self.assertEqual(got["p"].records, {("café", "rate"): 1.25, ("café", "date"): serial, ("grain", "rate"): -15})
            self.assertIn(("S1", "Prix été"), got["ws"].records)
            self.assertEqual(got["vf"].records["S1", "R3", "C4"], 2460677)
            self.assertEqual(got["vs"].records["S2", "R4", "C1"], "note")
        self.refused("- RawExcelWriter: {file: in.xls}", "only .xlsx", NotSupportedError)
        self.assertEqual(target.read_bytes(), source.read_bytes())

    def workbook(self, name="in.xlsx"):
        import datetime

        import openpyxl

        book = openpyxl.Workbook()
        book.active.title = "Data"
        for at, value in {"A1": "city", "B1": 2030, "B2": 1.5, "C2": True, "C4": "x" * 80, "D1": "EPS"}.items():
            book.active[at] = value
        book.create_sheet("Two words")["A2"] = datetime.datetime(2000, 1, 1, 12)
        book["Two words"]["B2"] = 0
        book["Two words"].merge_cells("C1:C2")
        book["Two words"]["C1"] = "both"
        book.save(self.dir / name)
        return book

    def test_reader(self):
        self.workbook()
        got = self.gdx("- RawExcelReader: {file: in.xlsx}")
        self.assertEqual({n: list(got[n].records) for n in "swrc"} | {"ws": list(got["ws"].records)}, {
            "s": [("S1",), ("S2",)], "w": [("Data",), ("Two words",)], "r": [(f"R{n}",) for n in range(1, 5)], "c": [(f"C{n}",) for n in range(1, 5)],
            "ws": [("S1", "Data"), ("S2", "Two words")]})
        self.assertEqual(got["vs"].records, {("S1", "R1", "C1"): "city", ("S1", "R1", "C4"): "EPS", ("S1", "R4", "C3"): "x" * 80, ("S2", "R1", "C3"): "both"})
        numbers = got["vf"].records
        self.assertEqual({k: v for k, v in numbers.items()}, {("S1", "R1", "C2"): 2030.0, ("S1", "R1", "C4"): 0.0, ("S1", "R2", "C2"): 1.5,
                                                             ("S1", "R2", "C3"): 1.0, ("S2", "R2", "C1"): 2451545.0, ("S2", "R2", "C2"): 0.0})
        self.assertTrue(is_eps(numbers[("S1", "R1", "C4")]))
        labels = {key[:3]: (key[3], text) for key, text in got["vu"].records.items()}
        self.assertEqual((labels[("S1", "R1", "C2")], labels[("S1", "R4", "C3")]), (("2030", "2030"), ("x" * 61 + "~1", "x" * 80)))
        self.assertEqual(labels[("S2", "R2", "C1")][0], "2000-01-01 12:00:00")
        got = self.gdx("- RawExcelReader: {file: in.xlsx, mergedCells: true, sName: sh, rowLabel: Z, vfName: num}")
        self.assertIn(("S2", "Z2", "C3"), got["vs"].records)
        self.assertTrue({"sh", "num"} <= set(got) and "s" not in got)

    def test_reader_refuses(self):
        import datetime

        for value, message in ((datetime.time(8), "without a date"), ("#N/A", "Excel error #N/A"), ("=NOSUCH(1)", "without a result")):
            book = self.workbook()
            book["Data"]["B3"] = value
            book.save(self.dir / "in.xlsx")
            with self.subTest(value=value):
                self.refused("- RawExcelReader: {file: in.xlsx}", f"Data!B3.*{message}")
        self.refused("- RawExcelReader: {file: none.xlsx}", "file not found")
        self.refused("- RawExcelReader: {file: in.xlsx, range: A1}", "option range", NotSupportedError)

    def test_writer(self):
        import openpyxl

        self.workbook()
        self.workbook("old.xlsx")
        change = "- PythonCode:\n    code: |\n      connect.container['vf'].setRecords([('S1', 'R9', 'C2', 6.5), ('S1', 'R1', 'C4', gams_eps)])\n"
        change = change.replace("gams_eps", "-0.0")
        self.gams(f"embeddedCode Connect:\n- RawExcelReader: {{file: in.xlsx}}\n{change}- RawExcelWriter: {{file: new.xlsx}}\n"
                  "- RawExcelWriter: {file: old.xlsx}\nendEmbeddedCode\n")
        new, old = (openpyxl.load_workbook(self.dir / name) for name in ("new.xlsx", "old.xlsx"))
        self.assertEqual((new.sheetnames, new["Data"]["B9"].value, new["Data"]["A1"].value, new["Data"]["D1"].value, new["Data"]["B1"].value),
                         (["Data", "Two words"], 6.5, "city", "EPS", None))
        self.assertEqual((old["Data"]["B9"].value, old["Data"]["B1"].value), (6.5, 2030))
        for records, message in (("[('S1', 'R1', 'C2', float('inf'))]", "INF, which is not a finite number"), ("[('S9', 'R1', 'C2', 1.0)]", "no name for sheet"),
                                 ("[('S1', 'Q1', 'C2', 1.0)]", "'Q1' is not R and a number"), ("[('S1', 'R1', 'C1', 1.0)]", "both a text and a number")):
            with self.subTest(records=records):
                self.refused(f"- RawExcelReader: {{file: in.xlsx}}\n- PythonCode:\n    code: |\n      connect.container['vf'].setRecords({records})\n"
                             "- RawExcelWriter: {file: bad.xlsx}", message)
                self.assertFalse((self.dir / "bad.xlsx").exists())
        self.refused("- RawExcelWriter: {file: bad.xlsx}", "ws is not in the Connect database")
        before = (self.dir / "old.xlsx").read_bytes()  # a refused write leaves the old workbook alone
        self.refused("- GAMSReader:\n- RawExcelWriter: {file: old.xlsx}", "same cell",
                     head="Set ws(*,*) / S1.Data /; Parameter vf(*,*,*) / S1.R1.C1 11, S1.R01.C1 22 /;")
        self.assertEqual((self.dir / "old.xlsx").read_bytes(), before)
        # two keys may share a sheet if their cells differ, and a text may stand for a number under another spelling
        self.gams("Set ws(*,*) / S1.Data, S2.data /, vs(*,*,*) / S1.R3.C1 'INF' /; Parameter vf(*,*,*) / S1.R1.C1 11, S2.R02.C1 22, S1.R03.C1 inf /;\n"
                  "embeddedCode Connect:\n- GAMSReader:\n- RawExcelWriter: {file: shared.xlsx}\nendEmbeddedCode\n")
        shared = openpyxl.load_workbook(self.dir / "shared.xlsx")
        self.assertEqual((shared.sheetnames, [shared["Data"][f"A{n}"].value for n in (1, 2, 3)]), (["Data"], [11, 22, "INF"]))
        self.refused("- RawExcelWriter: {file: bad.csv}", "only .xlsx", NotSupportedError)


if __name__ == "__main__":
    unittest.main()
