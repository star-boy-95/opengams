"""Ctrl-C during a solve ends the program at once, without a crash, and later solves work (issue #120)."""

import _imp
import contextvars
import ctypes
import importlib.util
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from contextlib import nullcontext, suppress
from pathlib import Path
from unittest import mock

from opengams import _backend
from opengams.ir import ObjSense, OptimizationProblem, ProblemType, VariableIR, VarType
from opengams.lang.grid import SolveGrid
from opengams.lang.runtime import GAMSRuntime
from opengams.solvers import base
from opengams.solvers._ipopt_capi import load_ipopt_library
from opengams.solvers.registry import DEFAULT_REGISTRY, solve_problem

ROOT = Path(__file__).resolve().parents[1]
RUST = _backend.select()[1] is not None  # the engine of run_gams and GAMSRuntime here
HAS_IPOPT = load_ipopt_library(required=False) is not None
SOLVERS = {solver["name"] for solver in DEFAULT_REGISTRY.list_solvers() if solver["available"]}
if "scipy" in SOLVERS and not importlib.util.find_spec("scipy.optimize._highspy"):
    SOLVERS.remove("scipy")  # it cannot be stopped before version 1.15

# Both would run for many minutes, so that a test in which Ctrl-C is lost exceeds its time limit
NLP = """
Positive Variable x; x.up = 1e11; Variable z; Equation f; f.. z =e= 1e-6*sqr(x);
Set r / r1*r1000 /; Model m / all /; {options} loop(r, Solve m using nlp maximizing z; );
"""
MIP = """
Set i / i1*i6 /, j / j1*j50 /; Parameter a(i,j), b(i); a(i,j) = uniformint(0,99); b(i) = floor(sum(j, a(i,j))/2);
Binary Variable x(j); Positive Variable s(i), t(i); Variable z; Equation e(i), o;
e(i).. sum(j, a(i,j)*x(j)) + s(i) - t(i) =e= b(i); o.. z =e= sum(i, s(i) + t(i));
Model m / all /; option resLim = 1000, optCr = 0; {options} Solve m using mip minimizing z;
"""
LP = "Positive Variable x; Variable z; Equation e; e.. z =e= x; Model m / all /; {options} Solve m using lp minimizing z;"
# Runs in a process of its own, as the old code crashed
START = """
import _thread, os, signal, sys, threading, time
from opengams import run_gams
from opengams.solvers import base
from opengams.solvers.registry import DEFAULT_REGISTRY

signal.signal(signal.SIGINT, signal.default_int_handler)  # a shell starts background jobs without it

def interrupt_after(seconds):  # no threading.Timer: an interrupt can hit the locks in its start
    _thread.start_new_thread(lambda: (time.sleep(seconds), signal.raise_signal(signal.SIGINT)), ())

def in_solver():  # called when a solver starts
    global wait
    seconds, wait = wait, None
    if seconds is not None and os.name == "nt":
        interrupt_after(seconds)
    elif seconds is not None:
        print("interrupt after", seconds, flush=True)

class Running(dict):
    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        if value[0] is not bool:  # that is an import, which cannot be stopped
            solving.set()
            in_solver()

wait, solving, base.running = None, threading.Event(), Running()

def interrupted(source, seconds, later):
    global wait
    run_gams(later)  # imports what the solver needs
    wait = seconds
    try:
        run_gams(source)
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("the interrupt was lost")
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    assert not base.running, "a solver works on"
    result = run_gams(later).solves[-1].result
    assert result.is_optimal, result
"""
SMALL = """Binary Variable x; Variable z; Equation e; e.. z =e= x; Model m / all /; {options}
Solve m using mip min z;"""
SMALL_NLP = "Variable x, z; Equation e; e.. z =e= sqr(x - 1); Model m / all /; {options} Solve m using nlp min z;"


class CtrlCTests(unittest.TestCase):
    def child(self, code, stderr=None, **values):
        header = "".join(f"{name} = {value!r}\n" for name, value in values.items())
        with tempfile.TemporaryFile("w+") as errors:
            with subprocess.Popen([sys.executable, "-c", header + START + textwrap.dedent(code)], cwd=ROOT,
                                  stdout=subprocess.PIPE, stderr=errors, text=True) as process:
                timer = threading.Timer(120, process.kill)
                timer.start()
                for line in process.stdout:
                    if line.startswith("interrupt after"):  # it is in the solver now
                        time.sleep(float(line.split()[-1]))
                        process.send_signal(signal.SIGINT)
                process.wait()
                timer.cancel()
            errors.seek(0)
            printed = errors.read()
        self.assertEqual(process.returncode, 0, printed[-3000:])
        if "solveLink" not in str(values):  # Python prints it when an interrupt of a worker arrives in a __del__ or the like
            self.assertNotIn("Exception ignored", printed)
        if stderr is not None:
            self.assertEqual(printed, stderr)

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
                interrupted(source, 0.01 * n, later)
        """, source=NLP.format(options="option nlp = ipopt;"), later=SMALL_NLP.format(options="option nlp = ipopt;"))

    def test_compiled_and_built_in_solvers(self):
        for solver in ("highs", "scipy", "scip", "glpk", "bnb"):
            with self.subTest(solver):
                if solver not in SOLVERS:
                    self.skipTest(f"{solver} is not installed")
                self.child("""
                    if solver in ("glpk", "bnb"):  # these do not use base.interruptible
                        solvers = type(DEFAULT_REGISTRY.get(solver))
                        real = solvers.solve
                        solvers.solve = lambda self, problem: (in_solver(), real(self, problem))[1]
                    for seconds in (0, 0.5):
                        interrupted(source, seconds, later)
                """, solver=solver, source=MIP.format(options=f"option mip = {solver};"),
                    later=SMALL.format(options=f"option mip = {solver};"))

    @unittest.skipUnless("clarabel" in SOLVERS, "needs Clarabel")
    def test_clarabel(self):
        self.child("""
            import clarabel
            if not hasattr(clarabel.DefaultSolver, "set_termination_callback"):
                sys.exit()  # it cannot be stopped before version 0.11
            class Slow:  # solves until it is stopped, as Clarabel is fast
                def __init__(self, *args):
                    self.real = real(*args)
                def set_termination_callback(self, callback):
                    self.callback = callback
                def solve(self):
                    while not self.callback(None):
                        solution = self.real.solve()
                    return solution
            real = clarabel.DefaultSolver
            slow, run = later + " ", run_gams
            def run_gams(source):
                clarabel.DefaultSolver = Slow if source == slow else real
                return run(source)
            for seconds in (0, 0.2):
                interrupted(slow, seconds, later)
        """, later=LP.format(options="x.lo = 1; option lp = clarabel;"))

    def test_asynchronous_solves(self):
        wait = "Scalar ready; ready = readyCollect(m.handle);"  # the end of the program would give up what has not started
        for solver in SOLVERS & {"highs", "bnb"}:
            with self.subTest(solver):
                options = f"option mip = {solver}, threadsAsync = 2; m.solveLink = 6;"
                self.child("""
                    if solver == "bnb":
                        solvers = type(DEFAULT_REGISTRY.get(solver))
                        real = solvers.solve
                        solvers.solve = lambda self, problem: (in_solver(), real(self, problem))[1]
                    interrupted(source, 0.1, later)
                """, solver=solver, source=MIP.format(options=options + "Solve m using mip minimizing z;") + wait,
                    later=SMALL.format(options=f"option mip = {solver};"))

    def test_interrupt_while_the_program_waits_for_its_asynchronous_solves(self):
        # Python 3.10-3.12: an interrupted Thread.join takes the thread for ended
        self.child("""
            from opengams.lang.grid import SolveGrid
            solvers = type(DEFAULT_REGISTRY.get("bnb"))
            real, end, working = solvers.solve, SolveGrid._end, []
            def solve(self, problem):
                working.append(1)
                solving.set()
                try:
                    return real(self, problem)
                finally:
                    working.pop()
            def waiting(grid):
                if grid._threads:
                    in_solver()
                end(grid)
            def closing(grid):
                if grid._threads:
                    solving.wait()  # close gives up what has not started
                return close(grid)
            close = SolveGrid.close
            solvers.solve, SolveGrid._end, SolveGrid.close = solve, waiting, closing
            for seconds in (0, 0.1, 0.3):
                solving.clear()
                wait = seconds
                try:
                    run_gams(source)
                except KeyboardInterrupt:
                    assert not working, "a solver works on"
                else:
                    raise AssertionError("the interrupt was lost")
            assert run_gams(later).solves[-1].result.is_optimal
        """, source=MIP.format(options="option mip = bnb; m.solveLink = 6;"), later=SMALL.format(options="option mip = bnb;"))

    @unittest.skipUnless(HAS_IPOPT, "needs IPOPT")
    def test_ipopt_in_a_callback_of_ipopt(self):
        self.child("""
            from opengams.solvers.nlsystem import CompiledNLSystem as system
            real, inner = system.objective, []
            def objective(self, x):
                if not inner:
                    inner.append(None)
                    inner[0] = run_gams(nested).solves[-1].result
                return real(self, x)
            system.objective = objective
            assert run_gams(later).solves[-1].result.is_optimal and inner[0].is_optimal
            inner.clear()  # and an interrupt stops both
            nested = source
            try:
                interrupt_after(0.3)
                run_gams(later)
            except KeyboardInterrupt:
                assert not base.running
            else:
                raise AssertionError("the interrupt was lost")
        """, source=NLP.format(options="option nlp = ipopt;"), nested=SMALL_NLP.format(options="option nlp = ipopt;"),
            later=SMALL_NLP.format(options="option nlp = ipopt;"))

    @unittest.skipUnless(HAS_IPOPT, "needs IPOPT")
    def test_an_interrupt_leaves_no_ipopt_problem(self):
        self.child("""
            from opengams.solvers import ipopt
            create, close, start, open_ = ipopt.IpoptCProblem.__init__, ipopt.IpoptCProblem.close, base._thread.start_new_thread, []
            def init(self, *args, **options):
                create(self, *args, **options)
                open_.append(self)
            def freed(self):
                close(self)
                open_[:] = [nlp for nlp in open_ if nlp is not self]
            run_gams(source)
            ipopt.IpoptCProblem.__init__, ipopt.IpoptCProblem.close = init, freed
            for after in (False, True):  # just before the thread starts, and just after it
                def start_new_thread(*args):
                    if after:
                        start(*args)
                    raise KeyboardInterrupt
                def interruptible(*args):
                    base._thread.start_new_thread = start_new_thread
                    try:
                        return base.interruptible(*args)
                    finally:
                        base._thread.start_new_thread = start
                ipopt.interruptible = interruptible
                for _ in range(20):
                    try:
                        run_gams(source)
                    except KeyboardInterrupt:
                        assert not open_, "a problem was not freed"
                    else:
                        raise AssertionError("the interrupt was lost")
        """, source=SMALL_NLP.format(options="option nlp = ipopt;"))

    @unittest.skipUnless(HAS_IPOPT, "needs IPOPT")
    def test_asynchronous_ipopt(self):
        options = "option nlp = ipopt, threadsAsync = 2; m.solveLink = 6;"
        wait = "Scalar ready; ready = readyCollect(m.handle);"
        self.child("interrupted(source, 0.1, later)", source=NLP.format(options=options) + wait,
                   later=SMALL_NLP.format(options="option nlp = ipopt;"))

    def test_a_program_that_ends_during_a_solve_in_a_thread(self):
        models = {solver: MIP.format(options=f"option mip = {solver};") for solver in ("highs", "scipy", "scip")}
        models["ipopt"] = NLP.format(options="option nlp = ipopt;")
        for solver in SOLVERS & set(models):
            with self.subTest(solver):  # Studio solves in such threads
                self.child("""
                    threading.Thread(target=run_gams, args=[source], daemon=True).start()
                    solving.wait()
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

    @unittest.skipUnless(hasattr(signal, "SIGUSR1") and HAS_IPOPT, "needs POSIX and IPOPT")
    def test_ipopt_leaves_signal_handlers_alone(self):
        self.child("""
            import faulthandler, tempfile
            calls = []
            handlers = {number: lambda number, frame: calls.append(number) for number in (signal.SIGUSR1, signal.SIGINT)}
            with tempfile.TemporaryFile() as dump:
                for number, handler in handlers.items():
                    signal.signal(number, handler)
                    faulthandler.register(number, dump, chain=True)  # in C, unknown to the signal module
                run_gams("Variable x, z; Equation e; e.. z =e= sqr(x - 1); Model q / all /; option nlp = ipopt; Solve q using nlp min z;")
                for number, handler in handlers.items():
                    size = os.fstat(dump.fileno()).st_size
                    signal.raise_signal(number)
                    assert os.fstat(dump.fileno()).st_size > size, "the handler in C is gone"
                    assert calls.pop() == number and signal.getsignal(number) is handler
        """)

    def test_a_program_with_small_thread_stacks(self):
        self.child("""
            def deep(n):  # needs a stack of C, also in new versions of Python
                return sorted([n - 1], key=deep) if n else []
            threading.stack_size(256 * 1024)
            assert base.interruptible(lambda: deep(300), bool) == [299]
            assert threading.stack_size() == 256 * 1024
        """)

    @unittest.skipUnless(hasattr(os, "fork"), "needs fork")
    def test_fork_during_a_solve(self):
        self.child("""
            import warnings
            warnings.simplefilter("ignore")  # Python 3.12 warns of every fork with threads
            solving, end = threading.Event(), threading.Event()
            def solve():
                solving.set()
                end.wait()
            thread = threading.Thread(target=base.interruptible, args=(solve, end.set), daemon=True)
            thread.start()
            solving.wait()
            child = os.fork()
            if not child:  # it has no other thread, so there is nothing to wait for when it ends
                os._exit(0 if not base.running and base.interruptible(lambda: 5, bool) == 5 else 1)
            assert os.waitpid(child, 0)[1] == 0
            assert base.running
            end.set()
            thread.join()
        """)


@unittest.skipIf(os.name == "nt" or signal.getsignal(signal.SIGINT) is signal.SIG_IGN, "no SIGINT for one process")
class ProgramTests(unittest.TestCase):
    """Ctrl-C after a message of the program, in the engine that OPENGAMS_BACKEND selects."""

    START = """
import logging, os, signal, sys, threading, time
from opengams import run_gams

signal.signal(signal.SIGINT, signal.default_int_handler)

class Ready(logging.Handler):
    def emit(self, record):
        if record.getMessage() == "solving":
            solving.set()
            print("solving", flush=True)

solving = threading.Event()
logging.getLogger("opengams").addHandler(Ready())
logging.getLogger("opengams").setLevel(logging.INFO)
"""
    READY = "File log; put_utility log 'log' / 'solving';"

    def child(self, code, seconds=0.0, **values):
        header = "".join(f"{name} = {value!r}\n" for name, value in values.items())
        with tempfile.TemporaryFile("w+") as errors:
            with subprocess.Popen([sys.executable, "-c", header + self.START + textwrap.dedent(code)], cwd=ROOT,
                                  stdout=subprocess.PIPE, stderr=errors, text=True) as process:
                timer = threading.Timer(60, process.kill)
                timer.start()
                if process.stdout.readline() == "solving\n" and seconds is not None:
                    time.sleep(seconds)
                    process.send_signal(signal.SIGINT)
                process.wait()
                timer.cancel()
            errors.seek(0)
            self.assertEqual((process.returncode, errors.read()), (0, ""))

    def programs(self):
        """Each would run for many minutes."""
        yield "loop", self.READY + " Scalar n / 0 /; while(1, n = n + 1);"
        for solver in sorted(SOLVERS & {"highs", "scipy", "bnb"}):
            yield solver, MIP.format(options=f"option mip = {solver}; {self.READY}")
        yield "asynchronous", MIP.format(options="option mip = bnb; m.solveLink = 6;") + self.READY + "Scalar r; r = readyCollect(m.handle);"
        if HAS_IPOPT:
            yield "ipopt", NLP.format(options=f"option nlp = ipopt; {self.READY}")

    @unittest.skipUnless(HAS_IPOPT, "needs IPOPT")
    def test_ipopt_at_many_moments(self):
        source = NLP.format(options=f"option nlp = ipopt; {self.READY}")
        for n in range(15):
            with self.subTest(n):
                self.child("""
                    try:
                        run_gams(source)
                    except KeyboardInterrupt:
                        pass
                    else:
                        raise AssertionError("the interrupt was lost")
                    assert run_gams(later).solves[-1].result.is_optimal
                """, 0.01 * n, source=source, later=SMALL_NLP.format(options="option nlp = ipopt;"))

    def test_asynchronous_solves(self):
        solves = {name: ("mip", MIP) for name in SOLVERS & {"highs"}} | {name: ("nlp", NLP) for name in SOLVERS & {"ipopt"}}
        for solver, (kind, model) in solves.items():
            with self.subTest(solver):
                options = f"option {kind} = {solver}, threadsAsync = 2; m.solveLink = 6;"
                source = model.format(options=options + (self.READY if kind == "nlp" else "")) + (self.READY if kind == "mip" else "")
                self.child("""
                    try:
                        run_gams(source)
                    except KeyboardInterrupt:
                        pass
                    else:
                        raise AssertionError("the interrupt was lost")
                    assert run_gams(later).solves[-1].result.is_optimal
                """, 0.1, source=source + "Scalar ready; ready = readyCollect(m.handle);", later=SMALL.format(options="option mip = bnb;"))

    def test_interrupt(self):
        for name, source in self.programs():
            for seconds in (0, 0.3):
                with self.subTest(name, seconds=seconds):
                    self.child("""
                        try:
                            run_gams(source)
                        except KeyboardInterrupt:
                            pass
                        else:
                            raise AssertionError("the interrupt was lost")
                        try:  # it has ended every process that it had started
                            raise AssertionError(f"process {os.waitpid(-1, os.WNOHANG)} is left")
                        except ChildProcessError:
                            pass
                        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
                        assert run_gams(later).solves[-1].result.is_optimal
                    """, seconds, source=source, later=SMALL.format(options="option mip = bnb;"))

    def test_the_end_during_a_solve_in_a_thread(self):
        for name, source in self.programs():
            with self.subTest(name):  # Studio solves in such threads
                self.child("""
                    threading.Thread(target=run_gams, args=[source], daemon=True).start()
                    solving.wait()
                """, None, source=source)


class InterruptibleTests(unittest.TestCase):
    def test_every_call_has_a_fresh_thread(self):
        local, calls = threading.local(), []

        def call():
            calls.append(getattr(local, "used", False))
            local.used = True

        for _ in range(3):
            base.interruptible(call, bool)
        self.assertEqual(calls, [False] * 3)

    @unittest.skipUnless("highs" in SOLVERS, "needs HiGHS")
    def test_highs_uses_the_threads_of_this_solve(self):
        import highspy

        if not hasattr(highspy.Highs, "getThreadSchedulerNumThreads"):
            self.skipTest("this HiGHS does not tell the number of its threads")
        real, used = highspy.Highs.run, {}

        def run(solver):
            result = real(solver)
            used.setdefault(threads, set()).add(solver.getThreadSchedulerNumThreads())
            return result

        with mock.patch.object(highspy.Highs, "run", run, create=True), mock.patch("os.cpu_count", return_value=4):
            for threads in (0, 2, 0, 1, 0):  # 0: as many as HiGHS likes
                GAMSRuntime().run_source(LP.format(options=f"option lp = highs, threads = {threads};"))
        self.assertEqual((used[1], used[2], len(used[0])), ({1}, {2}, 1))

    def test_the_context_of_the_caller(self):
        variable = contextvars.ContextVar("variable", default=0)
        for value in (1, 2):
            variable.set(value)
            self.assertEqual(base.interruptible(lambda: (variable.get(), variable.set(9))[0], bool), value)
            self.assertEqual(variable.get(), value)

    @unittest.skipUnless(importlib.util.find_spec("scipy"), "needs SciPy")
    def test_scipy_has_the_numpy_error_settings_of_the_caller(self):
        import numpy as np
        import scipy.optimize

        real, seen = scipy.optimize.linprog, []

        def linprog(*args, **options):
            seen.append(np.geterr()["invalid"])
            np.seterr(invalid="ignore")
            return real(*args, **options)

        with mock.patch("scipy.optimize.linprog", linprog):
            for setting in ("raise", "print"):
                with np.errstate(invalid=setting):
                    GAMSRuntime().run_source(LP.format(options="option lp = scipy;"))
                    self.assertEqual(np.geterr()["invalid"], setting)
        self.assertEqual(seen, ["raise", "print"])

    @unittest.skipUnless("scipy" in SOLVERS, "needs SciPy")
    def test_a_late_stop_reaches_no_other_scipy_solve(self):
        from opengams.solvers import external

        stops, frames = [], mock.Mock()
        with mock.patch.object(external, "interruptible", lambda call, stop: (stops.append(stop), call())[1]):
            self.assertEqual(external.run_scipy(lambda: 5), 5)
            with mock.patch.object(external.sys, "_current_frames", frames):
                stops[0]()
        frames.assert_not_called()

    def test_old_scip_that_takes_the_interrupt(self):
        from opengams.solvers import scip

        model = mock.Mock(spec=["addVar", "setObjective", "optimize", "getStatus"], **{"getStatus.return_value": "userinterrupt"})
        problem = OptimizationProblem("m", ProblemType.LP, ObjSense.MIN, "z", 0, [VariableIR(0, "z", (), VarType.FREE, 0.0, 9.0)], [])
        with mock.patch.dict(sys.modules, pyscipopt=mock.Mock(spec=["Model"], Model=lambda *_: model)), \
                mock.patch.object(scip, "_check_pyscipopt_available", return_value=True), \
                mock.patch.object(scip.signal, "raise_signal") as again, self.assertRaises(KeyboardInterrupt):
            scip.SCIPSolver().solve(problem)
        model.optimize.assert_called_once()
        again.assert_called_once_with(signal.SIGINT)

    def test_first_imports_are_in_another_thread(self):
        code = """
import sys, threading
from opengams import run_gams
class Finder:
    def find_spec(self, name, path=None, target=None):
        if name.partition(".")[0] in ("numpy", "scipy", "highspy", "clarabel", "pyscipopt"):
            frame = sys._getframe()  # find_spec of importlib asks as well, but does not run the module
            while frame and frame.f_code.co_name != "_find_and_load":
                frame = frame.f_back
            assert not frame or threading.current_thread() is not threading.main_thread(), name
sys.meta_path.insert(0, Finder())
run_gams(source)
"""
        for solver in SOLVERS & {"ipopt", "highs", "scipy", "scip", "clarabel"}:
            with self.subTest(solver):
                kind = "nlp" if solver == "ipopt" else "lp"
                source = LP.replace("using lp", f"using {kind}").format(options=f"x.lo = 1; option {kind} = {solver};")
                done = subprocess.run([sys.executable, "-c", f"source = {source!r}\n{code}"], cwd=ROOT, capture_output=True, text=True)
                self.assertEqual(done.returncode, 0, done.stderr[-2000:])

    def test_an_import_lock_left_by_an_interrupt(self):
        def solve(problem, _):
            _imp.acquire_lock()  # as after an interrupt in the import system
            raise KeyboardInterrupt

        def importable():
            lock = _imp.acquire_lock
            free = threading.Event()
            threading.Thread(target=lambda: (lock(), _imp.release_lock(), free.set()), daemon=True).start()
            return free.wait(60)

        for link in (2, 6):
            with self.subTest(link=link):
                runtime = GAMSRuntime(solve_callback=solve)
                with suppress(KeyboardInterrupt):
                    runtime.run_source(LP.format(options=f"option lp = simplex; m.solveLink = {link};"))
                self.assertTrue(importable())

    def test_interrupt_when_the_solver_has_just_ended(self):
        real, stop = base._thread.allocate_lock, mock.Mock()

        def allocate_lock():
            lock = real()

            def acquire(timeout=None):
                lock.acquire()
                if timeout is not None:
                    raise KeyboardInterrupt

            return mock.Mock(acquire=acquire, release=lock.release)

        with mock.patch.object(base._thread, "allocate_lock", allocate_lock), self.assertRaises(KeyboardInterrupt):
            base.interruptible(bool, stop)
        stop.assert_not_called()

    def test_calls_that_share_their_stop_function(self):
        ends = [threading.Event(), threading.Event()]
        threads = [threading.Thread(target=base.interruptible, args=(end.wait, bool)) for end in ends]
        for thread in threads:
            thread.start()
        while len(base.running) < 2:
            time.sleep(0.001)
        ends[0].set()
        threads[0].join()
        self.assertEqual(len(base.running), 1)
        ends[1].set()
        threads[1].join()
        self.assertEqual(base.running, {})

    def test_interrupts_while_the_solver_works(self):
        working, end, stop = threading.Event(), threading.Event(), mock.Mock()
        stop.side_effect = lambda: end.set() if stop.call_count == 3 else signal.default_int_handler(2, None)

        def call():
            working.set()
            end.wait()

        real = base._thread.start_new_thread
        start = lambda *args: (real(*args), working.wait(), signal.default_int_handler(2, None))  # noqa: E731
        with mock.patch.object(base._thread, "start_new_thread", start), self.assertRaises(KeyboardInterrupt):
            base.interruptible(call, stop)
        self.assertGreaterEqual(stop.call_count, 3)
        self.assertEqual(base.running, {})

    def test_interrupts_while_it_waits_for_the_solver_to_stop(self):
        class Running(dict):
            def __contains__(self, key):  # where the loop looks whether the solver still works
                looks.append(1)
                if len(looks) % 3:
                    raise KeyboardInterrupt
                return super().__contains__(key)

        lock, working, end, looks, stops, free = base.InterruptibleLock(), threading.Event(), threading.Event(), [], [], []

        def call():
            working.set()
            end.wait()
            free.append(lock.acquire(blocking=False))

        def stop():
            stops.append(1)
            if len(stops) == 5:
                end.set()

        real = base._thread.start_new_thread
        start = lambda *args: (real(*args), working.wait(), signal.default_int_handler(2, None))  # noqa: E731
        interrupts = mock.Mock(side_effect=KeyboardInterrupt)  # they come faster than the time between two stops
        with mock.patch.object(base._thread, "start_new_thread", start), mock.patch.object(base, "running", Running()), \
                mock.patch.object(base.time, "sleep", interrupts), self.assertRaises(KeyboardInterrupt), lock:
            try:
                base.interruptible(call, stop)
            finally:
                ended = end.is_set()
                end.set()
        self.assertTrue(ended, "it did not wait for the solver")
        self.assertEqual(free, [False], "the lock was free while the solver worked")

    @unittest.skipUnless(hasattr(signal, "setitimer"), "needs POSIX")
    def test_a_storm_of_interrupts(self):
        done = subprocess.run([sys.executable, "-c", """
import signal, threading
from opengams.solvers import base
lock, busy, early, free = base.InterruptibleLock(), [], [], []
def interrupt(*_):
    if busy:
        raise KeyboardInterrupt
def call():
    busy.append(1)
    end.acquire()
    free.append(lock.acquire(blocking=False))
    busy.clear()
def stop():
    stops.append(1)
    if len(stops) >= 20 and end.locked():  # an Event can stay locked if an interrupt hits it
        end.release()
signal.signal(signal.SIGALRM, interrupt)
for n in range(200):
    end, stops = threading.Lock(), []
    end.acquire()
    signal.setitimer(signal.ITIMER_REAL, 0.001, 0.0002 + 1e-6 * n)
    try:
        with lock:
            base.interruptible(call, stop)
    except KeyboardInterrupt:
        early.append(bool(busy))
    signal.setitimer(signal.ITIMER_REAL, 0)
assert early == [False] * 200 and free == early, (early.count(True), free.count(True))
"""], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])

    def test_the_import_lock_of_the_caller(self):
        _imp.acquire_lock()
        try:
            self.assertTrue(base.interruptible(lambda: (_imp.acquire_lock(), _imp.release_lock()), bool))
        finally:
            _imp.release_lock()  # RuntimeError if this thread does not have it any more

    @unittest.skipUnless(hasattr(signal, "setitimer"), "needs POSIX")
    def test_interrupts_around_a_lock(self):
        self.assertNotIn("__exit__", vars(base.InterruptibleLock))  # one in Python can be interrupted before it releases
        done = subprocess.run([sys.executable, "-c", """
import signal
from opengams.solvers.base import InterruptibleLock
lock = InterruptibleLock()
left = []
def interrupt(*_):
    if armed:
        raise KeyboardInterrupt
signal.signal(signal.SIGALRM, interrupt)
for n in range(3000):
    armed = True
    try:
        signal.setitimer(signal.ITIMER_REAL, 1e-6 * (1 + n % 60))
        while True:
            with lock:
                pass
    except KeyboardInterrupt:
        armed = False  # a late one goes nowhere
        left.append(lock._is_owned())
assert left == [False] * 3000
"""], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_interrupt_while_waiting_for_a_lock(self):
        for _ in range(10):
            lock, raised, waiting = base.InterruptibleLock(), [], threading.Event()

            def wait():
                try:
                    waiting.set()
                    with lock:
                        pass
                except KeyboardInterrupt:
                    raised.append(True)

            thread = threading.Thread(target=wait)
            with lock:
                thread.start()
                waiting.wait()  # it is past the start of the try now, or in it
                error = ctypes.py_object(KeyboardInterrupt)
                ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(thread.ident), error)
            thread.join()
            self.assertEqual(raised, [True])
            self.assertTrue(lock.acquire(timeout=60), "the lock was never released")

    def test_a_key_held_down_during_an_asynchronous_solve(self):
        solving, end = threading.Event(), time.monotonic() + 30

        class Alive:  # each wait for the worker is interrupted
            def __init__(self, lock):
                self.lock = lock

            def acquire(self, timeout):
                if not self.lock.acquire(timeout=0.001):
                    raise KeyboardInterrupt
                return True

        def solve(*_):
            solving.set()
            while time.monotonic() < end:
                time.sleep(0.001)

        def closing(grid):
            solving.wait()
            grid._threads = [(Alive(lock), begun) for lock, begun in grid._threads]
            return close(grid)

        close = SolveGrid.close
        with mock.patch.object(SolveGrid, "close", closing), self.assertRaises(KeyboardInterrupt):
            GAMSRuntime(solve_callback=solve).run_source(LP.format(options="option lp = simplex; m.solveLink = 6;"))
        self.assertLess(time.monotonic(), end, "the solve was not interrupted")

    def test_threads_started_at_the_same_time_have_a_large_stack(self):
        size, seen, real = [256 * 1024], [], base._thread.start_new_thread

        def stack_size(new):
            before = size[0]
            time.sleep(0.0005)  # so that another thread gets in between
            size[0] = new
            return before

        start = lambda *args: (time.sleep(0.0005), seen.append(size[0]), real(*args))  # noqa: E731
        threads = [threading.Thread(target=lambda: [base.interruptible(bool, bool) for _ in range(20)]) for _ in range(8)]
        with mock.patch.object(base.threading, "stack_size", stack_size), mock.patch.object(base._thread, "start_new_thread", start):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual((set(seen), size), ({16 << 20}, [256 * 1024]))

    def test_no_interrupt_arrives_in_the_start_of_a_worker(self):
        real, starts = threading.Thread.start, []
        start = lambda thread: (starts.append(threading.current_thread() is threading.main_thread()), real(thread))  # noqa: E731
        with mock.patch.object(threading.Thread, "start", start):
            GAMSRuntime().run_source(LP.format(options="x.lo = 1; option lp = simplex; m.solveLink = 7;"))
        self.assertEqual(starts, [False])

    def test_a_runtime_after_an_interrupt(self):
        def interrupt(problem, *_):
            if threading.current_thread() is threading.main_thread():
                raise KeyboardInterrupt
            return solve_problem(problem)

        real, ends = SolveGrid._end, []

        def end(grid):
            ends.append(1)
            if len(ends) == 1:
                raise KeyboardInterrupt
            real(grid)

        cases = [("Solve m using lp min z;", interrupt), ("m.solveLink = 6; Solve m using lp min z; m.solveLink = 2; Solve m using lp min z;", interrupt)]
        if not RUST:  # at the end of the program, in the background solves of the Python engine
            cases.append(("m.solveLink = 6; Solve m using lp min z;", None))
        for solves, callback in cases:
            with self.subTest(solves=solves):
                runtime = GAMSRuntime(solve_callback=callback)
                patch = nullcontext() if callback else mock.patch.object(SolveGrid, "_end", end)
                with patch, self.assertRaises(KeyboardInterrupt):
                    runtime.run_source(LP.replace("Solve m using lp minimizing z;", solves).format(options="option lp = simplex;"))
                runtime.solve_callback = None
                # The Rust engine leaves the context as it was before the program, which docs/RUST_ENGINE.md says
                self.assertEqual("m" in runtime.ctx.models, not RUST)
                ctx = runtime.run_source(LP.format(options="").split("Solve")[0] * RUST + "m.solveLink = 7; Solve m using lp min z;")
                self.assertTrue(ctx.solves[-1].result.is_optimal)


if __name__ == "__main__":
    unittest.main()
