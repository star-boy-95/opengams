"""Ctrl-C during a solve ends the program at once, without a crash, and later solves work (issue #120)."""

import os
import re
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

from opengams.solvers._ipopt_capi import load_ipopt_library
from opengams.solvers.registry import DEFAULT_REGISTRY

ROOT = Path(__file__).resolve().parents[1]
HAS_IPOPT = load_ipopt_library(required=False) is not None
SOLVERS = {solver["name"] for solver in DEFAULT_REGISTRY.list_solvers() if solver["available"]}

NLP = """
Positive Variable x; x.up = 1e11; Variable z; Equation f; f.. z =e= 1e-6*sqr(x);
Model m / all /; {options} Solve m using nlp maximizing z;
"""
# Market split problems: tiny, and out of reach of branch and bound within the time limit
MIP = """
Set i / i1*i6 /, j / j1*j50 /; Parameter a(i,j), b(i); a(i,j) = uniformint(0,99); b(i) = floor(sum(j, a(i,j))/2);
Binary Variable x(j); Positive Variable s(i), t(i); Variable z; Equation e(i), o;
e(i).. sum(j, a(i,j)*x(j)) + s(i) - t(i) =e= b(i); o.. z =e= sum(i, s(i) + t(i));
Model m / all /; option resLim = 20, optCr = 0; {options} Solve m using mip minimizing z;
"""
# Runs in a process of its own, as the old code crashed
START = """
import os, signal, subprocess, sys, threading, time
from opengams import run_gams

signal.signal(signal.SIGINT, signal.default_int_handler)  # a shell starts background jobs without it

def ctrl_c_after(seconds):
    print("sent", time.time() + seconds, flush=True)
    if os.name == "nt":
        threading.Timer(seconds, signal.raise_signal, [signal.SIGINT]).start()
    else:  # from outside, as an old PySCIPOpt lets no other thread run
        subprocess.Popen(["sh", "-c", f"sleep {seconds}; kill -INT {os.getpid()}"])

def interrupted(source, seconds):
    ctrl_c_after(seconds)
    try:
        run_gams(source)
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("the interrupt was lost")
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    later = run_gams("Variable x, z; Equation e; e.. z =e= sqr(x - 1); Model q / all /; Solve q using nlp minimizing z;")
    assert later.solves[-1].result.is_optimal
"""
# Compiled modules can turn an interrupt during their import into an ImportError
LOAD = """
run_gams(f"Binary Variable x; Variable z; Equation e; e.. z =e= x; Model q / all /; option mip = {solver}; Solve q using mip min z;")
"""


class CtrlCTests(unittest.TestCase):
    def child(self, code, stderr=None, **values):
        header = "".join(f"{name} = {value!r}\n" for name, value in values.items())
        done = subprocess.run([sys.executable, "-c", header + START + textwrap.dedent(code)], cwd=ROOT,
                              capture_output=True, text=True, timeout=120, check=False)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr[-3000:])
        self.assertNotIn("Exception ignored", done.stderr)
        if stderr is not None:
            self.assertEqual(done.stderr, stderr)
        for sent in re.findall(r"^sent (.*)", done.stdout, re.M)[-1:]:
            self.assertLess(time.time() - float(sent), 10, "seconds from Ctrl-C to the end of the process")

    @unittest.skipUnless(HAS_IPOPT, "needs IPOPT")
    def test_an_exception_in_any_callback_stops_ipopt(self):
        self.child("""
            from opengams.solvers.nlsystem import CompiledNLSystem as system
            for name in ("constraints", "objective", "gradient", "raw_jacobian", "raw_hessian"):
                for error in (KeyboardInterrupt, ValueError):
                    for last in (1, 7):
                        real, calls = getattr(system, name), []
                        def fail(self, *args):
                            calls.append(1)
                            if len(calls) == last:
                                raise error(name)
                            return real(self, *args)
                        setattr(system, name, fail)
                        try:
                            run_gams(source)
                        except error as exc:
                            assert str(exc) == name
                        else:
                            raise AssertionError(f"{name} lost {error}")
                        finally:
                            setattr(system, name, real)
                        assert len(calls) == last, f"{name} was called {len(calls)} times, not {last}"
        """, source=NLP.format(options="option nlp = ipopt;"))

    @unittest.skipUnless(HAS_IPOPT, "needs IPOPT")
    def test_ipopt_at_many_moments(self):
        self.child("""
            for n in range(15):
                interrupted(source, 0.1 + 0.01 * n)
        """, source=NLP.format(options="option nlp = ipopt;"))

    def test_compiled_and_built_in_solvers(self):
        for solver in ("highs", "scipy", "scip", "glpk", "bnb"):
            with self.subTest(solver):
                if solver not in SOLVERS:
                    self.skipTest(f"{solver} is not installed")
                self.child(LOAD + "interrupted(source, 1.0)", solver=solver, source=MIP.format(options=f"option mip = {solver};"))

    def test_asynchronous_solves(self):
        for solver in SOLVERS & {"highs", "bnb"}:
            with self.subTest(solver):
                options = f"option mip = {solver}, threadsAsync = 2; m.solveLink = 6; Solve m using mip minimizing z;"
                self.child(LOAD + "interrupted(source, 1.0)", solver=solver, source=MIP.format(options=options))

    @unittest.skipUnless(HAS_IPOPT, "needs IPOPT")
    def test_asynchronous_ipopt(self):
        options = "option nlp = ipopt, threadsAsync = 2; m.solveLink = 6; Solve m using nlp maximizing z;"
        self.child("""
            from opengams.solvers.nlsystem import CompiledNLSystem as system
            real = system.constraints
            system.constraints = lambda self, x: (time.sleep(0.01), real(self, x))[1]
            interrupted(source, 0.5)
        """, source=NLP.format(options=options))

    def test_a_program_that_ends_during_a_solve_in_a_thread(self):
        models = {"ipopt": NLP.format(options="option nlp = ipopt, resLim = 20;"), "highs": MIP.format(options="option mip = highs;")}
        for solver in SOLVERS & set(models):
            with self.subTest(solver):  # Studio solves in such threads
                self.child("""
                    from opengams.solvers.nlsystem import CompiledNLSystem as system
                    real = system.constraints
                    system.constraints = lambda self, x: (time.sleep(0.001), real(self, x))[1]
                    threading.Thread(target=run_gams, args=[source], daemon=True).start()
                    time.sleep(0.7)
                """, stderr="", source=models[solver])

    @unittest.skipIf(os.name == "nt" or signal.getsignal(signal.SIGINT) is signal.SIG_IGN, "no SIGINT for one process")
    def test_exit_code_of_the_command_line(self):
        with tempfile.TemporaryDirectory() as folder:
            model = Path(folder) / "m.gms"
            model.write_text('put_utility "log" / "solving";\n' + MIP.format(options="option mip = bnb;"), encoding="utf-8")
            with subprocess.Popen([sys.executable, "-m", "opengams", "run", str(model)], cwd=ROOT,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as process:
                process.stderr.readline()
                process.send_signal(signal.SIGINT)
                process.stderr.read()
            self.assertEqual(process.returncode, -signal.SIGINT)


if __name__ == "__main__":
    unittest.main()
