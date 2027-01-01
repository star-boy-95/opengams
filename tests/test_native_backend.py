"""Backend policy tests also run with a standard-library-only installation."""

from __future__ import annotations

import contextlib
import copy
import importlib.util
import io
import json
import logging
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import opengams
from opengams import _backend, _native_client
from opengams.doctor import _check_engine
from opengams.errors import (
    EvaluationError,
    NotSupportedError,
    OpenGAMSError,
    SolverError,
)
from opengams.gdx.model import is_na
from opengams.gdx.ogdx import export_symbol_csv
from opengams.lang.storage import ParamSymbol
from opengams.solvers.external import export_cplex_lp, export_mps
from opengams.studio.server import handle_run_request

WHEEL = _backend.installed()
DIAGNOSTIC = {"kind": "EvaluationError", "message": "original", "line": 3, "col": 0, "file": "inner.inc", "chain": [["main.gms", 2]]}
LP = "variable z; equation e; e.. z=g=3; model m/all/; solve m using lp min z;"


def backend(mode):
    return patch.dict(os.environ, OPENGAMS_BACKEND=mode)


class Selection(unittest.TestCase):
    def test_only_a_missing_engine_counts_as_not_installed(self):
        missing = ModuleNotFoundError("No Rust engine is installed: there is none for this computer", name="opengams_fast")
        with patch.object(_backend, "load", side_effect=missing):
            self.assertFalse(_backend.installed())
        for broken in (ModuleNotFoundError("x", name="numpy"), ImportError("does not match"), OSError("damaged")):
            with patch.object(_backend, "load", side_effect=broken), self.assertRaises(type(broken)):
                _backend.installed()

    def test_default_and_configuration(self):
        with patch.dict(os.environ), patch.dict(sys.modules, opengams_fast=None):
            os.environ.pop("OPENGAMS_BACKEND", None)
            with contextlib.redirect_stderr(io.StringIO()) as log:
                self.assertEqual(_backend.select(), ("auto", None))
                self.assertEqual(opengams.run_gams("scalar x /2/;").params["x"].get(()), 2)
            self.assertEqual(log.getvalue(), "")  # no package, no message
            self.assertEqual(_check_engine().summary, f"Engine: Python {opengams.__version__}")
            self.assertEqual(_check_engine().status, "ok")
            self.assertIn("not installed", _check_engine().detail)
            with backend("python"):
                self.assertEqual(_backend.select(), ("python", None))
                self.assertIn("OPENGAMS_BACKEND=python", _check_engine().detail)
            with backend("auto"):
                self.assertEqual(opengams.run_gams("scalar x /2/;").params["x"].get(()), 2)
                self.assertEqual(_check_engine().status, "warn")
                self.assertIn("pip install", _check_engine().fix)
            with backend("rust"):
                self.assertEqual(_check_engine().status, "fail")
                with self.assertRaisesRegex(OpenGAMSError, "Install opengams-fast"):
                    opengams.run_gams("")
            with backend("native"), self.assertRaisesRegex(OpenGAMSError, "python, rust or auto"):
                opengams.run_gams("")

    def test_auto_unavailable_reports_import_reason(self):
        for module, reason in ((None, "opengams_fast"), (object(), "does not match")):
            with backend("auto"), patch.dict(sys.modules, opengams_fast=module), patch(
                "sys.stderr", new_callable=io.StringIO
            ) as log:
                opengams.run_gams("scalar x;")
                self.assertIn(reason, log.getvalue())
                self.assertEqual(len(log.getvalue().splitlines()), 1)

        import builtins

        original = builtins.__import__

        def broken(name, *args, **kwargs):
            if name == "opengams_fast":
                raise OSError("broken library\nsecond line")
            return original(name, *args, **kwargs)

        with backend("auto"), patch("builtins.__import__", broken), patch(
            "sys.stderr", new_callable=io.StringIO
        ) as log:
            opengams.run_gams("scalar x;")
            self.assertIn("broken library second line", log.getvalue())
            self.assertEqual(len(log.getvalue().splitlines()), 1)

    def test_auto_runtime_and_input_notices(self):
        with patch.object(_backend, "select", return_value=("auto", object())), patch.object(
            _backend, "invoke", side_effect=AssertionError
        ), patch("sys.stderr", new_callable=io.StringIO) as log:
            rt = opengams.GAMSRuntime()
            with backend("python"), patch.object(_backend, "select", return_value=("python", None)):
                rt.run_source("scalar x;")
            rt.run_source("x=2;")
            for value in (float("inf"), float("nan")):
                opengams.run_gams("scalar a /1/;", param_overrides={"a": value})
            lines = log.getvalue().splitlines()
            self.assertEqual(len(lines), 3)
            for reason, line in zip(["continues"] + ["unsupported input"] * 2, lines):
                self.assertRegex(line, rf"using Python \(.*{reason}")

    def test_a_second_program_continues_only_in_python(self):
        first = "variable x; equation e; e.. x=e=3; model m /all/;"
        second = "solve m using lp minimizing x;"
        with backend("python"):
            rt = opengams.GAMSRuntime()
            rt.run_source(first)
        with backend("auto"), patch.object(_backend, "select", return_value=("auto", object())), patch(
            "sys.stderr", new_callable=io.StringIO
        ) as log:
            self.assertEqual(rt.run_source(second).solves[-1].result.objective_value, 3)
        self.assertEqual(len(log.getvalue().splitlines()), 1)

    def test_a_package_that_does_not_fit_is_reported_by_default(self):
        fake = SimpleNamespace(ABI_VERSION=_backend.ABI, __version__="0.0.0")
        with patch.dict(os.environ), patch.dict(sys.modules, opengams_fast=fake), contextlib.redirect_stderr(io.StringIO()) as log:
            os.environ.pop("OPENGAMS_BACKEND", None)
            self.assertEqual(_backend.select(), ("auto", None))
            self.assertIn("does not match", log.getvalue())
            self.assertEqual(_check_engine().status, "warn")

    def test_the_package_without_an_engine(self):
        root = Path(__file__).resolve().parents[1]
        code = ("import sys; sys.path[:0] = sys.argv[1:]; import opengams; from opengams.doctor import _check_engine; "
                "assert opengams.run_gams('scalar x /2/;').params['x'].get(()) == 2; r = _check_engine(); print(r.status, r.detail); "
                "import os; os.environ['OPENGAMS_BACKEND'] = 'rust'; r = _check_engine(); print(r.status, r.fix); "
                "opengams.run_gams('scalar x;')")
        env = {k: v for k, v in os.environ.items() if k != "OPENGAMS_BACKEND"}
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run([sys.executable, str(root / "packages/opengams-fast/without_engine.py"), folder], check=True, capture_output=True)
            (wheel,) = Path(folder).iterdir()
            self.assertEqual(wheel.name, f"opengams_fast-{opengams.__version__}-py3-none-any.whl")
            done = subprocess.run([sys.executable, "-c", code, str(wheel), str(root)], env=env, capture_output=True, text=True)
        # The package is installed, so the advice is a newer pip.
        advice = "Try a newer pip .*, or set OPENGAMS_BACKEND=python"
        self.assertRegex(done.stdout, f"\nfail {advice}")
        self.assertRegex(done.stderr, f"^Traceback[^$]*Rust engine unavailable .*{advice}\n$")
        self.assertRegex(done.stdout, "^ok .*No Rust engine is installed: there is none for this computer")

    def test_versions_agree(self):
        root = Path(__file__).resolve().parents[1]
        for name, text in (("pyproject.toml", '"opengams-fast=={}"'), ("packages/opengams-fast/pyproject.toml", '"opengams=={}"'),
                           ("packages/opengams-fast/Cargo.toml", 'version = "{}"')):
            self.assertIn(text.format(opengams.__version__), (root / name).read_text(encoding="utf-8"), name)

    def test_version_gate(self):
        for abi, version in ((1, opengams.__version__), (_backend.ABI, "wrong")):
            fake = SimpleNamespace(ABI_VERSION=abi, __version__=version)
            with patch.dict(sys.modules, opengams_fast=fake), backend("auto"):
                self.assertEqual(_backend.select(), ("auto", None))
                with backend("rust"), self.assertRaisesRegex(OpenGAMSError, "does not match|another version of OpenGAMS"):
                    _backend.select()

    def test_platform_verification_limits(self):
        engine = SimpleNamespace(HAS_MPFR=False, __version__=opengams.__version__)
        with backend("rust"), patch.object(_backend, "load", return_value=engine), patch.object(
            _backend, "_host_solvers", return_value=[]  # looks for programs with the real system's functions
        ):
            for system, missing in (("darwin", "MPFR/GMP"), ("win32", "MPFR/GMP"),
                                    ("linux", "MPFR/GMP")):
                with patch.object(sys, "platform", system):
                    self.assertIn(missing, _check_engine().detail)
                    with patch.object(_backend, "invoke", return_value={
                        "unsupported": dict(DIAGNOSTIC, message="IPOPT unavailable")
                    }), self.assertRaisesRegex(NotSupportedError, "OPENGAMS_BACKEND=python"):
                        opengams.run_gams(LP)

    def test_only_explicit_gap_can_retry(self):
        source = "scalar x /17/;"
        with patch.object(_backend, "select", return_value=("auto", object())), patch.object(_backend, "invoke") as call:
            call.return_value = {"unsupported": DIAGNOSTIC, "restart": True}
            self.assertEqual(opengams.run_gams(source).params["x"].get(()), 17)
            opts = json.loads(call.call_args.args[1])["job"]["options"]
            self.assertFalse(opts["allow_exec"])
            call.return_value = {"unsupported": dict(DIAGNOSTIC)}
            with self.assertRaisesRegex(NotSupportedError, "did not start it again"):
                opengams.run_gams(source)
            call.return_value = {"error": DIAGNOSTIC}
            with self.assertRaises(EvaluationError) as caught:
                opengams.run_gams(source)
            self.assertEqual(caught.exception.include_chain, (("main.gms", 2),))
            call.side_effect = OpenGAMSError("worker failed")
            with self.assertRaisesRegex(OpenGAMSError, "worker failed"):
                opengams.run_gams(source)
        with patch.object(_backend, "select", return_value=("rust", object())), patch.object(
            _backend, "invoke", return_value={"unsupported": DIAGNOSTIC}
        ), self.assertRaisesRegex(NotSupportedError, "Not supported by the Rust engine"):
            opengams.run_gams(source)

    def test_malformed_worker_reply(self):
        with self.assertRaisesRegex(OpenGAMSError, "Unexpected reply from the Rust engine"):
            _backend._decode("{}")

    @unittest.skipUnless(os.name == "posix", "uses a POSIX interval timer")
    def test_interrupt_during_blocked_read(self):
        import signal

        command = [sys.executable, "-I", "-c", "import time; time.sleep(3)"]
        previous = signal.signal(signal.SIGALRM, signal.default_int_handler)
        try:
            signal.setitimer(signal.ITIMER_REAL, 0.2)
            with self.assertRaises(KeyboardInterrupt):
                _native_client.request(command, b"{}", _backend._decode)
            self.assertIsNone(_native_client._idle)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)


@unittest.skipUnless(WHEEL, "install opengams-fast for integration tests")
class Native(unittest.TestCase):
    def setUp(self):
        # The first start can take a second on a slow computer.
        for change in (backend("rust"), patch.object(_native_client, "LONG", float("inf"))):
            change.start()
            self.addCleanup(change.stop)
        self.addCleanup(_native_client.close)

    def test_reuse_resets_job_and_random_state(self):
        src = "scalar x; x=uniform(0,1); display x;"
        first = opengams.run_gams(src)
        worker = _native_client._idle
        self.assertIsNotNone(worker)
        with self.assertRaises(EvaluationError):
            opengams.run_gams("scalar other /1/; execseed=9; abort 'stop';")
        second = opengams.run_gams(src)
        self.assertIs(worker, _native_client._idle)
        self.assertEqual(first.params["x"].get(()), second.params["x"].get(()))
        self.assertNotIn("other", second.params)
        self.assertEqual(first.displays, second.displays)
        with patch.dict(os.environ, OPENGAMS_WORKER_TEST="changed"):
            opengams.run_gams(src)
            self.assertIsNot(worker, _native_client._idle)
            self.assertIsNotNone(worker.proc.poll())
            worker = _native_client._idle
            opengams.run_gams(LP)
            self.assertIs(worker, _native_client._idle)

    def test_a_long_run_leaves_no_worker(self):
        with patch.object(_native_client, "LONG", 0):
            opengams.run_gams("scalar a;")
        self.assertIsNone(_native_client._idle)

    def test_a_solver_that_is_not_there_is_reported_as_in_python(self):
        def message(src):
            ours = opengams.run_gams(src).solves[-1].result
            with backend("python"):
                python = opengams.run_gams(src).solves[-1].result
            self.assertEqual(ours.model_status, python.model_status)
            return ours.message, python.message

        for bound in (3, 5):  # the second has no solution
            ours, python = message(
                f"variable z; equation e; e.. z =e= {bound}; z.up = 4; model m /all/; option lp = cplex; "
                "solve m using lp minimizing z;")
            self.assertEqual(ours, python)
        notice = "Requested solver 'conopt' is not available; starting with 'ipopt' under automatic selection; "
        for value, ending in (
            (4, "Locally optimal solution found"),
            (-1, "No feasible point found near the start (largest violation = 1.000e+00)"),
        ):  # after the notice, Python repeats what IPOPT says
            ours, python = message(
                f"variables x, z; equations e, f; e.. z =e= x; f.. sqr(x) =e= {value}; x.l = 1; model m /all/; "
                "option nlp = conopt; solve m using nlp minimizing z;")
            self.assertEqual(ours, notice + ending)
            self.assertTrue(python.startswith(notice + "IPOPT: "), python)

    def test_interrupted_or_crashed_worker_is_discarded(self):
        with backend("auto"), patch.object(_backend, "fallback", side_effect=AssertionError):
            for interrupt in (True, False):
                opengams.run_gams("scalar first;")
                worker = _native_client._idle

                def fail(data, interrupt=interrupt, worker=worker):
                    if interrupt:
                        worker.proc.stdin.write(data + b"\n")
                        worker.proc.stdin.flush()
                        raise KeyboardInterrupt
                    worker.proc.kill()
                    worker.proc.wait()
                    return worker.proc.stdout.readline()

                with patch.object(worker, "exchange", fail), self.assertRaises(
                    KeyboardInterrupt if interrupt else OpenGAMSError
                ):
                    opengams.run_gams("scalar stale;")
                self.assertIsNone(_native_client._idle)
                self.assertIsNotNone(worker.proc.poll())
                ctx = opengams.run_gams("scalar fresh;")
                self.assertIn("fresh", ctx.params)
                self.assertNotIn("stale", ctx.params)

    def test_a_later_program_repeats_nothing_of_the_first(self):
        with tempfile.TemporaryDirectory() as root:
            log = Path(root, "log.txt")
            programs = [
                "variable x; equation e; e.. x=e=3; model m /all/; execute 'echo once >> log.txt';",
                "execseed=5;",
                "abort 'stop';",
            ]
            for mode in ("auto", "rust"):
                for program in programs:
                    for later in ("auto", "rust", "python"):
                        with self.subTest(mode=mode, program=program, later=later):
                            log.unlink(missing_ok=True)
                            rt = opengams.GAMSRuntime(base_dir=root, allow_exec=True)
                            with backend(mode), contextlib.suppress(EvaluationError):
                                rt.run_source(program)
                            refused = self.assertRaisesRegex(NotSupportedError, "OPENGAMS_BACKEND=python before the first")
                            with backend(later), refused if later == "python" else contextlib.nullcontext():
                                self.assertEqual(rt.run_source("scalar a /1/;").params["a"].get(()), 1)
                            if "once" in program:
                                self.assertEqual(log.read_text().split(), ["once"])

    def test_a_second_name_of_a_file_is_never_restored_halfway(self):
        source = (
            "$include input.inc\n$echo scalar a /9/; > out.gdx\n"
            "execute_unload 'out.gdx', a;\nexecseed=1e21;\ndisplay a;"
        )
        for mode in ("python", "auto", "rust"):
            with self.subTest(mode), backend(mode), tempfile.TemporaryDirectory() as root:
                given = Path(root, "input.inc")
                given.write_text("scalar a /3/;\n")
                os.link(given, Path(root, "out.gdx"))
                if mode == "python":
                    self.assertEqual(opengams.run_gams(source, base_dir=root).params["a"].get(()), 3)
                else:
                    with self.assertRaises(NotSupportedError):
                        opengams.run_gams(source, base_dir=root)
                # What the program wrote stays, as in Python.
                self.assertEqual(given.read_text(), "scalar a /9/;\n")

    def test_a_stopped_run_leaves_no_copies(self):
        source = "$echo new > old.txt\n$echo x > %gams.scrdir%x\n$echo started > started.txt\nwhile(1, a=1;);"
        code = (
            "import sys, opengams; opengams.run_gams('scalar a;\\n' + sys.argv[1], base_dir='.')"
        )
        stops = [(None, False)] if os.name == "nt" else [
            (signal.SIGINT, False), (signal.SIGTERM, False), (signal.SIGKILL, False),
            # As from timeout or a closed terminal, which reach the worker too
            (signal.SIGINT, True), (signal.SIGTERM, True), (signal.SIGHUP, True),
        ]
        for stop, group in stops:
            if stop is not None and signal.getsignal(stop) == signal.SIG_IGN:
                continue  # inherited by the run, for example from nohup
            with self.subTest(stop, group=group), tempfile.TemporaryDirectory() as root:
                work, temporary = Path(root, "work"), Path(root, "temporary")
                work.mkdir()
                temporary.mkdir()
                (work / "old.txt").write_text("old")
                env = os.environ | dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(temporary)) | {"OPENGAMS_BACKEND": "auto"}
                run = subprocess.Popen([sys.executable, "-c", code, source], cwd=work, env=env, stderr=subprocess.DEVNULL, start_new_session=group)
                try:
                    limit = time.monotonic() + 30
                    while not (work / "started.txt").exists() and time.monotonic() < limit:
                        time.sleep(0.02)
                    self.assertTrue([p for p in temporary.rglob("*") if p.is_file()])
                finally:
                    run.kill() if stop is None else os.killpg(run.pid, stop) if group else run.send_signal(stop)
                    run.wait(60)
                # Without its caller the worker cleans up by itself.
                limit = time.monotonic() + 10
                while list(temporary.iterdir()) and time.monotonic() < limit:
                    time.sleep(0.02)
                self.assertEqual(list(temporary.iterdir()), [])
                self.assertEqual((work / "old.txt").read_text(), "new\n")

    def test_unusable_folder_or_option(self):
        for options, reason in (
            ({"base_dir": "missing"}, "working folder"),
            ({"gams_args": {"u1": 5}}, "wrong type"),
            ({"solver": 5}, "wrong type"),
        ):
            with self.subTest(options), patch("sys.stderr", new_callable=io.StringIO) as log:
                with backend("auto"):
                    ctx = opengams.run_gams("scalar a /3/;", **options)
                self.assertEqual(ctx.params["a"].get(()), 3)
                self.assertRegex(log.getvalue(), rf"^OpenGAMS: using Python \(.*{reason}.*\)\n$")
                with backend("rust"), self.assertRaisesRegex(NotSupportedError, reason):
                    opengams.run_gams("scalar a /3/;", **options)
                self.assertIsNone(_native_client._idle.proc.poll())

    def test_solves_name_the_solver_that_ran_and_how_they_ended(self):
        lp = "variable z; positive variable x; equation e, f; e.. z=e=x; f.. x=g={}; x.up=5; model m/all/; solve m using lp min z;"
        for solver, bound, name, message in (
            (None, 3, "highs", "HighsModelStatus.kOptimal"),
            ("simplex", 3, "simplex", "Optimal solution found"),
            ("scipy", 3, "highs", r"HighsModelStatus.kOptimal \(with the settings of SciPy\)"),
            ("simplex", 8, "simplex", r"Model is infeasible"),
            ("highs", 8, "highs", r"HighsModelStatus.kInfeasible"),
        ):
            with self.subTest(solver=solver, bound=bound), backend("rust"):
                ctx = opengams.run_gams(lp.format(bound), solver=solver)
                result = ctx.solves[-1].result
                self.assertEqual(result.solver_name, name)
                self.assertRegex(result.message, "^" + message)
                listing = opengams.generate_listing(ctx)
                self.assertIn(result.message, listing)
                self.assertIn(f"SOLVER  {name.upper()}", listing)

    def test_symbols_keep_the_order_of_declaration(self):
        from opengams.cli import main
        from opengams.gdx.binary import GdxFile

        source = (
            "set z /b, a/, a1 /x, y/; alias (z, k), (a1, c); scalar zebra /3/, apple /1/;\n"
            "variables v, o; equations f, e; e.. o =e= 1; f.. v =e= o;\n"
            "model n /e/, m /all/; solve n using lp min o; execute_unload 'all.gdx';"
        )
        seen = []
        for mode in ("python", "rust"):
            with backend(mode), tempfile.TemporaryDirectory() as root:
                Path(root, "order.gms").write_text(source)
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(main(["run", f"{root}/order.gms", "--json", "--ogdx", f"{root}/end.gdx"]), 0)
                ctx = opengams.run_gams(source, base_dir=root)
                tables = [list(t) for t in (ctx.sets, ctx.aliases, ctx.params, ctx.vars, ctx.eqs, ctx.models)]
                files = [list(GdxFile(f"{root}/{name}.gdx").symbols) for name in ("end", "all")]
                names = re.findall(r'"(\w+)": [\[{]', out.getvalue())
            seen.append((tables, files, names))
        self.assertEqual(seen[0], seen[1])
        self.assertEqual(seen[0][0][2], ["zebra", "apple"])

    def test_list_of_solvers_belongs_to_the_active_engine(self):
        from opengams.cli import main

        with patch.object(_backend, "find_spec", return_value=None), patch.dict(os.environ):
            os.environ.pop("OPENGAMS_IPOPT_LIB", None)
            for mode in ("rust", "auto", "python"):
                with backend(mode), contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(main(["solvers"]), 0)
                text = out.getvalue()
                self.assertEqual("Engine: Rust" in text, mode != "python")
                if mode != "python":
                    self.assertRegex(text, r"highs +available .*part of opengams-fast")
                    self.assertRegex(text, r"scipy +available .*same HiGHS")
                    self.assertRegex(text, r"ipopt +not installed")

    def test_a_solver_added_in_python_needs_the_python_engine(self):
        from opengams.solvers.registry import DEFAULT_REGISTRY
        from opengams.solvers.simplex import SimplexLPSolver

        class Mine(SimplexLPSolver):
            name = "mine"

        with patch.dict(DEFAULT_REGISTRY._solvers, mine=Mine()):
            with backend("auto"), contextlib.redirect_stderr(io.StringIO()) as log:
                self.assertEqual(opengams.run_gams(LP).solves[0].result.objective_value, 3)
                self.assertEqual(log.getvalue(), "")
                for source, options in ((LP, {"solver": "mine"}), ("option lp = mine; " + LP, {})):
                    self.assertEqual(opengams.run_gams(source, **options).solves[0].result.objective_value, 3)
            self.assertEqual(len(log.getvalue().splitlines()), 2)
            with backend("rust"), self.assertRaisesRegex(NotSupportedError, "solver mine works only with the Python engine"):
                opengams.run_gams(LP, solver="mine")

    def test_outputs_name_the_version(self):
        with tempfile.TemporaryDirectory() as folder, backend("rust"):
            Path(folder, "model.gms").write_text("scalar a /1/; execute_unload 'a.gdx', a;", encoding="utf-8")
            done = subprocess.run(
                [sys.executable, "-m", "opengams", "run", "model.gms"],
                cwd=folder, check=False, capture_output=True, text=True,
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn(f"OpenGAMS {opengams.__version__} ", done.stdout)
            self.assertIn(f"OpenGAMS {opengams.__version__}".encode(), Path(folder, "a.gdx").read_bytes())

    def test_messages_of_a_program_are_printed_once(self):
        said = "$log from log\nput_utility 'log' / 'from put'; execute 'echo from command';"
        gap = f"put_utility 'log' / 'from put'; option lp = glpk; {LP}"
        for source, expected in ((said, ["from log", "from put", "from command"]),
                                 (said + " scalar a; a = 1/0;", ["from log", "from put", "from command"]),
                                 (gap, ["from put"])):
            for mode in ("python", "auto"):
                with self.subTest(source, mode=mode), backend(mode), self.assertLogs("opengams", "INFO") as logs, patch.object(
                    _backend, "_host_solvers", return_value=["glpk"]
                ), contextlib.redirect_stderr(io.StringIO()):
                    try:
                        opengams.run_gams(source, allow_exec=True)
                    except OpenGAMSError:
                        pass
                    self.assertEqual([r.getMessage().strip() for r in logs.records if r.levelname == "INFO"], expected)

    def test_solver_that_only_python_has(self):
        with patch.object(_backend, "_host_solvers", return_value=["glpk", "scip"]):
            with backend("rust"), self.assertRaisesRegex(NotSupportedError, "solver GLPK works only with the Python engine"):
                opengams.run_gams(LP, solver="GLPK")
            for name in ("glpk", "scip"):
                source = f"option lp = {name}; {LP}"
                with backend("rust"), self.assertRaisesRegex(NotSupportedError, f"solver '{name}' works only with"):
                    opengams.run_gams(source)
                with backend("auto"), contextlib.redirect_stderr(io.StringIO()) as err:
                    try:  # Python has the last word, also if the solver is not really there
                        opengams.run_gams(source)
                    except OpenGAMSError:
                        pass
                self.assertRegex(err.getvalue(), rf"using Python line 1 .*solver '{name}'")
            with backend("rust"):
                self.assertEqual(len(opengams.run_gams(LP).solves), 1)

    def test_a_solver_of_python_beside_a_command(self):
        # The command runs once: Python starts before it, also if only an included file names the solver.
        command = "execute 'echo ran >> ran.txt';"
        for main, included in ((f"{command} option lp = scip; {LP}", ""), (f"{command}\n$include part.inc\n{LP}", "option lp = scip;"),
                               (f"{LP} if (z.l < 0,\n$include part.inc\n);", f"{command} option lp = scip;")):
            with self.subTest(main), tempfile.TemporaryDirectory() as folder, backend("auto"), patch.object(
                _backend, "_host_solvers", return_value=["scip"]
            ), contextlib.redirect_stderr(io.StringIO()) as err:
                Path(folder, "part.inc").write_text(included)
                try:  # Python has the last word, also if the solver is not really there
                    opengams.run_gams(main, base_dir=folder, allow_exec=True)
                except OpenGAMSError as exc:
                    self.assertNotIn("already", str(exc))
                self.assertRegex(err.getvalue(), "^OpenGAMS: using Python.*solver '?scip'? works only with the Python engine")
                ran = Path(folder, "ran.txt")
                self.assertEqual(ran.read_text().split() if ran.exists() else [], ["ran"] * main.startswith(command))
        # A command of the compiler comes first. Then the error says what to do.
        with tempfile.TemporaryDirectory() as folder, backend("auto"), patch.object(_backend, "_host_solvers", return_value=["scip"]):
            Path(folder, "part.inc").write_text("option lp = scip;")
            with self.assertRaisesRegex(NotSupportedError, "Set OPENGAMS_BACKEND=python to run the program in Python"):
                opengams.run_gams(f"$call echo ran >> ran.txt\n$include part.inc\n{LP}", base_dir=folder, allow_exec=True)
            self.assertEqual(Path(folder, "ran.txt").read_text().split(), ["ran"])

    def test_a_solver_in_the_place_of_a_built_in_one(self):
        from opengams.solvers.registry import DEFAULT_REGISTRY
        from opengams.solvers.simplex import SimplexLPSolver

        used = []

        class Mine(SimplexLPSolver):
            name = "highs"

            def solve(self, *args, **kwargs):
                used.append(True)
                return super().solve(*args, **kwargs)

        with patch.dict(DEFAULT_REGISTRY._solvers, highs=Mine()), backend("auto"), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(opengams.run_gams(LP).solves[0].result.objective_value, 3)
        self.assertTrue(used)
        self.assertIn("solver highs works only with the Python engine", err.getvalue())

    def test_clarabel_is_part_of_the_engine(self):
        qcp = ("variables x, y, z; equations f, g; f.. z =e= sqr(x-1) + sqr(y-2) + x*y; g.. x + y =l= 2; "
               "model m /all/; solve m using qcp min z;")
        with backend("rust"):
            name, listed = _backend.solvers()
            self.assertTrue(name)
            self.assertTrue(next(s for s in listed if s["name"] == "clarabel")["available"])
            for source, status in ((LP, 1), (qcp, 2)):
                result = opengams.run_gams(source, solver="clarabel").solves[-1].result
                self.assertEqual((result.solver_name, int(result.model_status)), ("clarabel", status), result.message)
                self.assertEqual(result.message, "Clarabel status: Solved")
            with self.assertRaisesRegex(SolverError, "Clarabel requires convex quadratic forms; objective equation f"):
                opengams.run_gams(qcp.replace("sqr(x-1)", "-sqr(x-1)"), solver="clarabel")
            with self.assertRaisesRegex(SolverError, "Solver 'clarabel' does not support NLP models"):
                opengams.run_gams(qcp.replace("using qcp", "using nlp"), solver="clarabel")

    def test_solvers_that_the_engine_leaves_out(self):
        with backend("rust"), patch.object(_backend, "_host_solvers", return_value=[]), self.assertRaisesRegex(
            SolverError, "'glpk' is not part of the Rust engine. Choose 'highs' for this LP"
        ):
            opengams.run_gams(f"option lp = glpk; {LP}")
        with backend("rust"), patch.object(_backend, "_host_solvers", return_value=["glpk"]), self.assertRaisesRegex(
            NotSupportedError, "choose 'highs' instead"
        ):
            opengams.run_gams(f"option lp = glpk; {LP}")

    @unittest.skipUnless(os.name == "posix", "signals")
    def test_interrupt_of_an_idle_worker_is_silent(self):
        # A notebook interrupts the whole process group when its kernel ends.
        code = (
            "import opengams, os, signal, time; from opengams import _native_client as c; c.LONG = 1e9\n"
            "opengams.run_gams('scalar a;'); p = c._idle.proc; os.kill(p.pid, signal.SIGINT); time.sleep(.3)\n"
            "assert p.poll() is None; opengams.run_gams('scalar a;'); assert c._idle.proc is p"
        )
        env = os.environ | {"OPENGAMS_BACKEND": "rust"}
        done = subprocess.run([sys.executable, "-c", code], check=False, env=env, capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stderr), (0, ""))

    def test_background_calls_use_fresh_processes(self):
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=1) as pool:
            ctx = pool.submit(opengams.run_gams, "scalar n /7/;").result()
        self.assertEqual(ctx.params["n"].get(()), 7)
        self.assertIsNone(_native_client._idle)

    def test_mixed_override_keys_keep_dotted_labels(self):
        source = ("set i /'a.1', b/, j /x, y/; parameter p(i, j); "
                  "scalar t; t = sum((i,j), p(i,j));")
        overrides = {"p": {"a.1.x": 100, ("b", "y"): 200}}
        for mode in ("python", "rust", "auto"):
            with self.subTest(mode=mode), backend(mode), patch.object(
                _backend, "fallback", side_effect=AssertionError
            ):
                ctx = opengams.run_gams(source, param_overrides=overrides)
                self.assertEqual(ctx.params["t"].get(()), 300)
                self.assertEqual(ctx.params["p"].get(("a.1", "x")), 100)
                self.assertEqual(ctx.params["p"].get(("b", "y")), 200)

    def test_auto_runs_a_project_with_files_commands_and_python(self):
        (command, script) = (f'"{sys.executable}" double.py', (
            "from pathlib import Path\n"
            "n = int(Path('in.txt').read_text())\n"
            "Path('out.inc').write_text(f'b = {2 * n};')\n"
            "print('doubled', n)\n"
            "with open('calls.txt', 'a') as log: print('once', file=log)\n"))
        source = f"""$call {command}
scalar a /1/, b, c;
$include out.inc
file f /in.txt/; put f '7' putclose;
execute.checkErrorLevel '{command}';
put_utility 'exec' / 'echo utility';
execute_unload 'data.gdx', a, b;
a = 0; execute_load 'data.gdx', a;
embeddedCode Python:
gams.set('c', [next(iter(gams.get('b'))) + 100])
endEmbeddedCode c
{LP}
execute_unload 'result.gdx', a, b, c, z;
"""
        seen = {}
        for mode in ("python", "auto"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as folder, backend(mode), patch.object(
                _backend, "fallback", side_effect=AssertionError
            ):
                root = Path(folder)
                (root / "in.txt").write_text("4")
                (root / "double.py").write_text(script)
                ctx = opengams.run_gams(source, base_dir=folder, allow_exec=True)
                self.assertEqual((root / "calls.txt").read_text().split(), ["once"] * 2)
                self.assertEqual((root / "out.inc").read_text(), "b = 14;")
                self.assertTrue((root / "result.gdx").is_file())
                seen[mode] = (
                    [ctx.params[k].get(()) for k in "abc"], ctx.log, ctx.solves[0].result.objective_value
                )
        self.assertEqual(seen["python"], seen["auto"])
        self.assertEqual(seen["auto"][0], [1, 8, 108])

    def test_auto_never_repeats_a_command(self):
        start = "$echo written >> note.txt\n"
        command = "execute 'echo ran >> calls.txt';\n"
        gap = "execseed=1e21;\n"
        for source, restarts in ((start + gap + command, True), (start + command + gap, False)):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as folder, backend("auto"), patch(
                "sys.stderr", new_callable=io.StringIO
            ) as log:
                if restarts:
                    opengams.run_gams(source, base_dir=folder, allow_exec=True)
                else:
                    with self.assertRaisesRegex(NotSupportedError, "did not start it again in Python"):
                        opengams.run_gams(source, base_dir=folder, allow_exec=True)
                self.assertEqual(log.getvalue().count("using Python"), restarts)
                for name, word in (("note.txt", "written"), ("calls.txt", "ran")):
                    self.assertEqual(Path(folder, name).read_text().split(), [word])

    def test_auto_does_not_run_commands_without_permission(self):
        for source in ("execute 'echo no > out.txt';", "$call echo no > out.txt",
                       "put_utility 'exec' / 'echo no > out.txt';",
                       "embeddedCode Python:\nopen('out.txt', 'w')\nendEmbeddedCode"):
            errors = []
            for mode in ("python", "auto"):
                with tempfile.TemporaryDirectory() as folder, backend(mode), patch.object(
                    _backend, "fallback", side_effect=AssertionError
                ), self.assertRaisesRegex(OpenGAMSError, "disabled by default") as caught:
                    opengams.run_gams(source, base_dir=folder)
                self.assertFalse(Path(folder, "out.txt").exists())
                errors.append(str(caught.exception))
            self.assertEqual(*errors)

    def test_nested_models_choose_their_own_engine(self):
        for mode in ("python", "rust", "auto"):
            with self.subTest(mode=mode), backend(mode), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                (root / "child.gms").write_text("scalar b; b = 2*%x%; execute_unload 'child.gdx', b;")
                ctx = opengams.run_gams(
                    "scalar b; execute.checkErrorLevel 'gams child --x=21'; execute_load 'child.gdx', b;",
                    base_dir=folder, allow_exec=True)
                self.assertEqual(ctx.params["b"].get(()), 42)
                self.assertTrue((root / "child.lst").is_file())

    # Writes a.txt and b.gdx, waits a second and then needs Python.
    WAITS = (
        "$onecho > a.txt\nnew\n$offecho\nscalar a /1/, t; execute_unload 'b.gdx', a; t = timeelapsed;"
        "repeat(a = a; until timeelapsed - t > 1); execseed=1e21;"
    )

    def test_auto_keeps_what_another_program_wrote(self):
        from threading import Thread

        with tempfile.TemporaryDirectory() as root:
            old, new = Path(root, "a.txt"), Path(root, "b.gdx")
            old.write_text("old")

            def change():
                while not new.exists():
                    time.sleep(0.01)
                time.sleep(0.2)
                old.write_text("foreign")

            other = Thread(target=change)
            other.start()
            with backend("auto"), self.assertRaisesRegex(
                NotSupportedError, "(?s)could not be undone: another program has changed .*a.txt.*did not start it again"
            ):
                opengams.run_gams(self.WAITS, base_dir=root, allow_file_io=True)
            other.join()
            self.assertEqual(old.read_text(), "foreign")
            self.assertTrue(new.exists())

    def test_two_runs_in_one_folder(self):
        with tempfile.TemporaryDirectory() as root:
            Path(root, "a.txt").write_text("old")
            Path(root, "m.gms").write_text(self.WAITS)
            run = [sys.executable, "-m", "opengams.cli", "run", "m.gms"]
            runs = [
                subprocess.Popen(run, cwd=root, env={**os.environ, "OPENGAMS_BACKEND": "auto"},
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                for _ in range(2)
            ]
            said = [r.communicate(timeout=60)[0] for r in runs]
            # Each run ends in Python or with an error, never with a lost or half file.
            self.assertTrue(all("using Python" in s or "did not start it again" in s for s in said), said)
            self.assertEqual(Path(root, "a.txt").read_text(), "new\n", said)
            self.assertEqual(sorted(os.listdir(root)), ["a.txt", "b.gdx", "m.gms"], said)

    def test_a_job_ends_with_its_caller(self):
        with tempfile.TemporaryDirectory() as root:
            Path(root, "m.gms").write_text(
                self.WAITS.replace("execseed=1e21;", "file f /late.txt/; put f 'x'; putclose;"))
            run = subprocess.Popen(
                [sys.executable, "-m", "opengams.cli", "run", "m.gms"], cwd=root,
                env={**os.environ, "OPENGAMS_BACKEND": "rust"}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            while not Path(root, "b.gdx").exists():
                self.assertIsNone(run.poll())
                time.sleep(0.01)
            run.kill()
            run.wait()
            time.sleep(2)
            self.assertEqual(sorted(os.listdir(root)), ["a.txt", "b.gdx", "m.gms"])

    def test_commands_of_the_guide(self):
        guide = Path(__file__).resolve().parents[1] / "docs" / "RUST_ENGINE.md"
        shells = [
            ("powershell", ".ps1", "powershell -NoProfile -ExecutionPolicy Bypass -File", '$env:OPENGAMS_BACKEND = "python"'),
            ("bat", ".bat", "cmd /d /c", "set OPENGAMS_BACKEND=python"),
        ] if os.name == "nt" else [("bash", ".sh", "sh -e", "export OPENGAMS_BACKEND=python")]
        text = guide.read_text(encoding="utf-8")
        for language, ending, shell, back in shells:
            with self.subTest(language), tempfile.TemporaryDirectory() as root:
                example, = [
                    block for block in re.findall(rf"```{language}\n(.*?)```", text, re.S) if "opengams run" in block
                ]
                self.assertIn(back, example)
                model = [sys.executable, "-m", "opengams.cli", "library", "show", "trnsport"]
                Path(root, "trnsport.gms").write_bytes(subprocess.run(model, capture_output=True, check=True).stdout)
                Path(root, "guide" + ending).write_text(
                    f"opengams doctor\n{example}opengams doctor\n"
                )
                path = os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"]
                env = {k: v for k, v in os.environ.items() if k != "OPENGAMS_BACKEND"} | {"PATH": path}
                done = subprocess.run([*shell.split(), "guide" + ending], cwd=root, env=env, capture_output=True, text=True)
                said = done.stdout + done.stderr
                self.assertRegex(done.stdout, r"153\.67", said)
                self.assertRegex(done.stdout, rf"(?s)Engine: Rust {opengams.__version__}.*Engine: Python {opengams.__version__}", said)
                self.assertNotIn("using Python", said)

    def test_clocks_of_the_system(self):
        seen = {}
        for mode in ("python", "rust"):
            with backend(mode):
                p = opengams.run_gams("scalar now, cpu, heap; now = jnow; cpu = timeexec; heap = heapsize;").params
            seen[mode] = [p[name].get(()) for name in ("now", "cpu", "heap")]
        (now, cpu, heap), (then, _, other) = seen["rust"], seen["python"]
        self.assertAlmostEqual(now, then, delta=0.01)
        self.assertTrue(0 <= cpu < 60)
        self.assertEqual(heap > 0, other > 0)

    def test_one_file_through_two_folder_names(self):
        with tempfile.TemporaryDirectory() as root:
            real, link = Path(root, "real"), Path(root, "link")
            real.mkdir()
            if os.name == "nt":  # a junction needs no special rights
                subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(real)], check=True, stdout=subprocess.DEVNULL)
            else:
                link.symlink_to(real, target_is_directory=True)
            old = real / "a.txt"
            old.write_text("old")
            source = (
                f"$echo one > '{link / 'a.txt'}'\n$echo two >> '{old}'\n$echo x > '{link / 'b.txt'}'\n"
                "execseed=1e21;"
            )
            with backend("rust"), self.assertRaises(NotSupportedError):
                opengams.run_gams(source, base_dir=str(real), allow_file_io=True)
            self.assertEqual((old.read_text(), os.listdir(real)), ("old", ["a.txt"]))
            self.assertTrue(link.is_dir())

    def test_files_outside_the_model_folder(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / "model").mkdir()
            (root / "common.inc").write_text("scalar a /3/;")
            for mode in ("python", "auto"):
                with self.subTest(mode=mode), backend(mode), patch.object(
                    _backend, "fallback", side_effect=AssertionError
                ):
                    ctx = opengams.run_gams(
                        f"$include ../common.inc\nexecute_unload '../{mode}.gdx', a; a = 0;"
                        f"execute_load '../{mode}.gdx', a;", base_dir=root / "model")
                    self.assertEqual(ctx.params["a"].get(()), 3)
                    self.assertTrue((root / f"{mode}.gdx").is_file())

    def test_expanded_absolute_paths(self):
        for mode in ("python", "rust", "auto"):
            with self.subTest(mode=mode), backend(mode), tempfile.TemporaryDirectory() as folder:
                root = Path(folder).resolve()
                (root / "input.inc").write_text("scalar n /5/;\n")
                src = (
                    f"$include '{root / 'input.inc'}'\n"
                    f"$set outdir {root}\n"
                    "$echo n=n+1; > '%outdir%/next.inc'\n"
                    "$include '%system.fp%next.inc'\n"
                    f"execute_unload '{root / 'result.gdx'}',n; n=0; "
                    "execute_load '%outdir%/result.gdx',n; "
                    f"file f /'{root / 'result.txt'}'/; put f 'done'; putclose;"
                )
                with patch.object(_backend, "fallback", side_effect=AssertionError):
                    ctx = opengams.run_gams(src, base_dir=root, filename=str(root / "main.gms"))
                self.assertEqual(ctx.params["n"].get(()), 6)
                self.assertEqual((root / "result.txt").read_text().strip(), "done")
                self.assertTrue((root / "result.gdx").is_file())
                self.assertEqual((root / "next.inc").read_text().strip(), "n=n+1;")

    def test_echo_cannot_leave_the_model_folder(self):
        with tempfile.TemporaryDirectory() as folder:
            parent = Path(folder).resolve()
            root = parent / "work"
            root.mkdir()
            outside = parent / "work-other"
            outside.mkdir()
            target = outside / "note.txt"
            target.write_text("unchanged")
            for path in (target, root / ".." / outside.name / target.name):
                for mode in ("rust", "auto"):
                    with self.subTest(path=path, mode=mode), backend(mode), patch.object(
                        _backend, "fallback", side_effect=AssertionError
                    ), self.assertRaises(OpenGAMSError):
                        opengams.run_gams(f"$echo no > '{path}'", base_dir=root)
                    self.assertEqual(target.read_text(), "unchanged")
            if os.name != "nt":
                (root / "link").symlink_to(outside, target_is_directory=True)
                with self.assertRaisesRegex(OpenGAMSError, "may only write below"):
                    opengams.run_gams(f"$echo no > '{root / 'link' / target.name}'", base_dir=root)
                self.assertEqual(target.read_text(), "unchanged")

    def test_absolute_writes_are_discarded_on_unsupported(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            target = root / "note.txt"
            target.write_text("before\n")
            src = f"$echo once >> '{target}'\nexecseed=1e21;"
            with self.assertRaises(NotSupportedError):
                opengams.run_gams(src, base_dir=root)
            self.assertEqual(target.read_text(), "before\n")
            with backend("auto"), patch("sys.stderr", new_callable=io.StringIO) as log:
                opengams.run_gams(src, base_dir=root)
                self.assertEqual(len(log.getvalue().splitlines()), 1)
            self.assertEqual(target.read_text().splitlines(), ["before", "once"])

    @unittest.skipUnless(os.name == "nt", "Windows drive and verbatim paths")
    def test_windows_path_spellings(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            for parent in (root.as_posix(), str(root).swapcase(), "\\\\?\\" + str(root)):
                with self.subTest(parent=parent):
                    out = root / "note.txt"
                    opengams.run_gams(f"$echo once > '{parent}\\note.txt'", base_dir=root)
                    self.assertEqual(out.read_text().strip(), "once")
                    out.unlink()

    def test_auto_reads_loops_and_solves(self):
        with tempfile.TemporaryDirectory() as folder, backend("auto"), patch(
            "opengams.lang.runtime.parse_gams", side_effect=AssertionError
        ):
            src = ("$echo scalar a /0/; > child.inc\n$include child.inc\n"
                   "while(a<2, a=a+1); execute_unload 'data.gdx',a; a=0; execute_load 'data.gdx',a;"
                   "file f /out.txt/; put f 'hello'/; putclose;" + LP)
            ctx = opengams.run_gams(src, base_dir=folder)
            self.assertEqual(Path(folder, "child.inc").read_bytes(), b"scalar a /0/;" + os.linesep.encode())
            self.assertEqual(ctx.params["a"].get(()), 2)
            self.assertEqual(ctx.solves[0].result.objective_value, 3)
            self.assertEqual(Path(folder, "out.txt").read_text().strip(), "hello")

    def test_error_publishes_gap_discards(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder, "note.txt")
            target.write_text("before\n")
            src = "$echo once >> note.txt\n" + LP + "\nexecseed=1e21;"
            with self.assertRaises(NotSupportedError):
                opengams.run_gams(src, base_dir=folder)
            self.assertEqual(target.read_text(), "before\n")
            with backend("auto"), patch("sys.stderr", new_callable=io.StringIO) as log:
                ctx = opengams.run_gams(src, base_dir=folder)
                self.assertEqual(len(ctx.solves), 1)
                self.assertEqual(len(log.getvalue().splitlines()), 1)
                self.assertIn("line 3", log.getvalue())
            self.assertEqual(target.read_text().splitlines(), ["before", "once"])
            with backend("auto"), self.assertRaises(EvaluationError):
                opengams.run_gams("$echo error >> note.txt\nabort 'stop';", base_dir=folder)
            self.assertEqual(target.read_text().splitlines(), ["before", "once", "error"])

    def test_auto_pure_job_uses_native(self):
        with backend("auto"), patch("opengams.lang.runtime.parse_gams", side_effect=AssertionError):
            ctx = opengams.run_gams("set i /One,Two/; parameter p(i); p(i)=ord(i); display i,p;")
        self.assertEqual(ctx.spell(("one",)), ("One",))
        self.assertEqual(ctx.displays[1].data, {("one",): 1, ("two",): 2})

    def test_results_before_an_error_stay_available(self):
        seen = []
        for mode in ("python", "rust"):
            rt = opengams.GAMSRuntime()
            with backend(mode), self.assertRaises(EvaluationError):
                rt.run_source("scalar a /2/; a = a + 1; display a;" + LP + "abort 'stop';")
            seen.append((rt.ctx.params["a"].get(()), rt.ctx.displays[0].data, len(rt.ctx.solves), rt.ctx.vars["z"].level[()]))
        self.assertEqual(*seen)

    def test_the_process_environment(self):
        source = """scalar a, b, c, d, e, f, g, present, dropped;
$if setenv OgOne present=1;
a=%sysenv.OgOne%;
b=%sysenv.ogone%;
$setenv ogTwo 3
c=%sysenv.OgTwo%;
d=%sysenv.ogTWO%;
e=%sysenv.ogTwo%;
$setenv OGTWO 4
f=%sysenv.ogTwo%;
$dropenv OGTWO
$if setenv ogTwo g=1;
$dropenv OgOne
$if not setenv OgOne dropped=1;"""
        for mode in ("python", "rust"):
            with self.subTest(mode=mode), backend(mode), patch.dict(os.environ, OgOne="1", OgTwo="2"):
                params = opengams.run_gams(source).params
                found = [params[k].get(()) for k in "abcdef"]
                # OgTwo, ogTwo and OGTWO are one variable on Windows and three elsewhere.
                self.assertEqual(found, [1, 1, 3, 3, 3, 4] if os.name == "nt" else [1, 1, 2, 3, 3, 3])
                self.assertEqual([params[k].get(()) for k in ("present", "dropped")], [1, 1])
                self.assertEqual(bool(params["g"].get(())), os.name != "nt")
        # The names of Windows, checked on every system.
        with backend("python"), patch.dict(os.environ, OGONE="1", OGTWO="2"), \
                patch("opengams.lang.preprocessor._env_name", str.upper):
            params = opengams.run_gams(source).params
            self.assertEqual([params[k].get(()) for k in "abcdef"], [1, 1, 3, 3, 3, 4])
            self.assertFalse(params["g"].get(()))

    def test_solver_setup_does_not_change_the_program_environment(self):
        source = """scalar visible /0/;
$if setenv OPENGAMS_IPOPT_LIB visible=1;"""
        with patch.dict(os.environ):
            os.environ.pop("OPENGAMS_IPOPT_LIB", None)
            for mode in ("python", "rust"):
                with self.subTest(mode=mode), backend(mode):
                    self.assertEqual(opengams.run_gams(source).params["visible"].get(()), 0)

    def test_variables_that_the_program_asked_for(self):
        seen = []
        for mode in ("python", "rust"):
            rt = opengams.GAMSRuntime()
            with backend(mode):
                rt.run_source(
                    "$setglobal a 1\n$setlocal a 2\n$if setglobal a $log a\n$setglobal b 1\n$if set b $log b\n"
                    "$setlocal c 1\n$if set c $log %c%\n$setglobal d 1\nscalar x;"
                )
            seen.append(rt.ctx.values_read)
        self.assertEqual(seen, [{"a": ["1"], "b": ["1"]}] * 2)

    def test_manage_names_the_largest_gap(self):
        from opengams.manage.runner import _solver_report

        source = (
            "set i /U, v/; positive variable x(i); variable z; x.up(i) = 1; equations f, e(i); f.. z =e= 0;"
            "e(i).. sqr(x(i)) =e= 3; model m /all/; solve m using nlp min z;"
        )
        with backend("python"):
            solve, = opengams.run_gams(source).solves
        expected = _solver_report(solve.problem, solve.result, None)
        self.assertIn("The largest gap was in equation e(u) (2 in model units).", expected)
        reports = []
        with backend("rust"):
            _backend.run(opengams.GAMSRuntime(), source, manage_targets={}, on_report=reports.append)
        gap, name = reports[0]["equation_gap"]
        self.assertEqual((round(gap, 5), name), (2, "e(u)"))

    def test_label_spelling_and_special_values(self):
        ctx = opengams.run_gams("set i /'Ä','ä'/; variable x(i); x.l('Ä')=inf; display x.l;")
        self.assertEqual(list(ctx.labels.values()), ["Ä", "ä"])
        self.assertTrue(ctx.vars["x"].level.special)
        self.assertEqual(ctx.displays[0].data[("Ä",)], float("inf"))

    def test_the_command_line_needs_no_python_objects_for_a_listing(self):
        from opengams.cli import main

        with tempfile.TemporaryDirectory() as folder:
            model = Path(folder, "m.gms")
            model.write_text("$title T\nset i /b, a/; parameter p(i) /a 1/; scalar q /1/; " + LP + " p('b')=z.l; display 'x', i, p, q, z.l;")
            shown = {}
            for name, options in {"listing": [], "json": ["--json"]}.items():
                out = io.StringIO()
                with backend("rust"), contextlib.redirect_stdout(out):
                    if name == "listing":
                        with patch("opengams._native_results.context", side_effect=AssertionError):
                            self.assertEqual(main(["run", str(model), "--lst", f"{folder}/x.lst", "--param", "q=2"]), 0)
                            # Reject the name before the first solve.
                            wrong = io.StringIO()
                            with contextlib.redirect_stdout(wrong), self.assertRaisesRegex(OpenGAMSError, "nosuch"):
                                main.__globals__["_cmd_run"](main.__globals__["build_parser"]().parse_args(
                                    ["run", str(model), "--param", "nosuch=2"]))
                    else:
                        self.assertEqual(main(["run", str(model), *options, "--param", "q=2"]), 0)
                shown[name] = out.getvalue()
            expected = json.loads(shown["json"])["listing"]
            clean = lambda text: re.sub(r"LIMIT .*", "", text)
            self.assertEqual(clean(shown["listing"]), clean(expected) + "\n")
            self.assertEqual(wrong.getvalue(), "")
            self.assertEqual(Path(folder, "x.lst").read_text() + "\n", shown["listing"])

    def test_messages_appear_while_the_program_runs(self):
        source = ("$log one\nfile f; put_utility f 'log' / 'two'; execute 'echo three'; put_utility f 'log' / 'four';")
        seen = []
        handler = logging.Handler()
        handler.emit = lambda record: seen.append(record.getMessage())
        log = logging.getLogger("opengams")
        log.addHandler(handler)
        self.addCleanup(log.removeHandler, handler)
        level = log.level
        log.setLevel(logging.INFO)
        self.addCleanup(log.setLevel, level)
        from opengams import _native_host as services

        run_command = services.run_command
        with backend("rust"), patch.object(services, "run_command", lambda *a: (seen.append("command"), run_command(*a))[1]):
            opengams.GAMSRuntime(allow_exec=True).run_source(source)
        self.assertEqual(seen, ["one", "two", "command", "three", "four"])
        seen.clear()  # Python starts again, but says nothing twice
        gap = source.replace("execute 'echo three'", LP.replace("solve", "option lp=glpk; solve"))
        with backend("auto"), patch.object(_backend, "_host_solvers", lambda: ["glpk"]), contextlib.redirect_stderr(io.StringIO()):
            with contextlib.suppress(OpenGAMSError):
                opengams.run_gams(gap)
        self.assertEqual(seen[:2], ["one", "two"])
        self.assertEqual(seen.count("one"), 1)

    def test_packed_records(self):
        source = ("set i /b 'text', a/, ij(i,i) /b.a, a.b 'pair'/, none(i), u /b, a/, uv(i,i) /b.a/; parameter p(i,i), q(i), s /na/;"
                  "p('a','b')=1.5; p('b','a')=eps; p('a','a')=-inf; q('b')=na;\n$onundf\nq('a')=undf;"
                  "variable x(i); x.lo('b')=0; x.up(i)=eps;")
        shown = []
        for mode in ("python", "rust"):
            with backend(mode):
                ctx = opengams.run_gams(source)
            shown.append([(s.elements, s.element_descs) for s in ctx.sets.values()]
                         + [[(k, repr(v), is_na(v)) for k, v in sorted(p.values.items())] for p in ctx.params.values()]
                         + [(sorted(f.items()), f.special) for f in ctx.vars["x"].fields()])
        self.assertEqual(*map(repr, shown))
        self.assertEqual(shown[0][0], ([("b",), ("a",)], {("b",): "text"}))

    def test_manage_preserves_completed_reports_on_failure(self):
        reports = []
        rt = opengams.GAMSRuntime(allow_exec=True, record_solve=lambda _: self.fail("unexpected callback"))
        with self.assertRaises(EvaluationError):
            _backend.run(rt, LP + " abort 'stop';", manage_targets={}, on_report=reports.append)
        self.assertEqual([r["objective_value"] for r in reports], [3])

    def test_nonlinear_rows_and_indexed_overrides(self):
        src = ("set i /a,b/; parameter p(i) /a 2,b 3/; variable x(i),z; equation cost;"
               "cost.. z=e=sum(i,p(i)*sqr(x(i))); model m/all/; solve m using nlp min z;")
        ctx = opengams.run_gams(src, param_overrides={"p": {("a",): 4}}, check_only=True)
        row = ctx.solves[0].problem.equations[0]
        self.assertFalse(row.is_linear)
        self.assertEqual(row.eval_residual([7, 1, 1])[0], 0)
        self.assertIn("sqr", opengams.generate_listing(ctx))

    def test_cli_json_export_preprocesses_once(self):
        from opengams.cli import main

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            model = root / "example.gms"
            model.write_text("$echo once >> calls.txt\nscalar a /2/;")
            with patch("opengams.lang.runtime.parse_gams", side_effect=AssertionError):
                self.assertEqual(main(["export", str(model), "--format", "json", "-o", str(root / "out.json")]), 0)
            self.assertEqual((root / "calls.txt").read_text().splitlines(), ["once"])
            self.assertTrue(json.loads((root / "out.json").read_text()))

    def test_model_text_is_the_same_as_in_python(self):
        from opengams.cli import main
        from opengams.studio.server import handle_export_request

        source = ("set i /a, 'b c'/; positive variable x(i); integer variable n; free variable z; parameter p /2/; n.up = 9; "
                  "equations obj, c(i); obj.. z =e= p*sum(i, x(i)) + n; c(i).. x(i) + n =g= 1; model m /all/; solve m using mip min z;")
        again = " p = x.l('a') + 3; solve m using mip min z;"
        with tempfile.TemporaryDirectory() as directory:
            for text in (source, source + again):
                Path(directory, "m.gms").write_text(text)
                for form in ("lp", "mps"):
                    results = []
                    for mode in ("python", "rust"):
                        out = Path(directory, f"{mode}.{form}")
                        with backend(mode), contextlib.redirect_stdout(io.StringIO()):
                            self.assertEqual(main(["export", f"{directory}/m.gms", "--format", form, "--param", "p=4", "-o", str(out)]), 0)
                            status, reply = handle_export_request({"source": text, "format": form, "param_overrides": {"p": 4}})
                        self.assertEqual((status, reply["content"]), (200, out.read_text()))
                        results.append(out.read_text())
                    self.assertEqual(*results)

    def test_model_text_that_cannot_be_written(self):
        from opengams.cli import main

        with tempfile.TemporaryDirectory() as directory, backend("rust"):
            model = Path(directory, "m.gms")
            for source, options, said in (
                ("parameter p /1/;", (), "contains no Solve statement"),
                (LP, ("--param", "nosuch=1"), "Unknown parameter"),
                (LP.replace("z=g=3", "z=g=sqr(z)").replace("lp", "qcp"), (), "Cannot export nonlinear problem to CPLEX LP format"),
                ("scalar x; x = 1/0;", (), "division by zero"),
            ):
                model.write_text(source)
                error = io.StringIO()
                with contextlib.redirect_stderr(error):
                    self.assertNotEqual(main(["export", str(model), "--format", "lp", *options]), 0)
                self.assertIn(said.lower(), error.getvalue().lower())

    def test_doctor_and_studio(self):
        self.assertEqual(_check_engine().summary, f"Engine: Rust {opengams.__version__}")
        with backend("python"):
            self.assertIn("Clear it to use Rust", _check_engine().detail)
        with patch.dict(os.environ):
            os.environ.pop("OPENGAMS_BACKEND", None)
            self.assertEqual(_check_engine().summary, f"Engine: Rust {opengams.__version__}")
        status, data = handle_run_request({"source": LP})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["solves"][0]["objective_value"], 3)
        self.assertEqual(handle_run_request({"source": "$include missing.inc"})[0], 400)

    def test_infeasible_after_optimal_uses_reference_objective(self):
        src = LP + " z.fx=1; solve m using lp min z;"
        with backend("python"):
            expected = opengams.run_gams(src)
        actual = opengams.run_gams(src)
        self.assertIsNone(actual.solves[-1].result.objective_value)
        self.assertEqual(str(actual.models["m"].results["objval"]), str(expected.models["m"].results["objval"]))

    def test_multiple_solves_and_overrides(self):
        src = ("scalar a /2/; variable z; equation e; e..z=g=a; model m/all/; solve m using lp min z;"
               "a=4; solve m using lp min z; display z.l;")
        ctx = opengams.run_gams(src, param_overrides={"a": 3, "missing": 1})
        self.assertEqual(ctx.unknown_param_overrides, ["missing"])
        self.assertEqual(ctx.initial_params["a"].get(()), 3)
        self.assertEqual([s.problem.equations[0].rhs for s in ctx.solves], [3, 4])
        self.assertEqual(ctx.displays[0].data, 4)
        self.assertIn("SOLVE #2", opengams.generate_listing(ctx))
        self.assertEqual(opengams.run_gams(src, check_only=True).solves[0].result.solver_name, "check-only")

    def test_files_and_diagnostic(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "child.inc").write_text("scalar a;\na=missing;")
            with self.assertRaises(EvaluationError) as caught:
                opengams.run_gams("$include child.inc", base_dir=folder, filename="outer.gms")
            exc = caught.exception
            self.assertEqual((exc.file, exc.line, exc.include_chain), ("child.inc", 2, (("outer.gms", 1),)))
            opengams.run_gams("file f /out.txt/; put f 'hello'/; putclose; scalar a /42/;"
                              "execute_unload 'data.gdx',a;", base_dir=folder)
            self.assertEqual((root / "out.txt").read_text().strip(), "hello")
            with backend("python"):
                ctx = opengams.run_gams("scalar a; execute_load 'data.gdx',a;", base_dir=folder)
            self.assertEqual(ctx.params["a"].get(()), 42)

    def test_the_callers_functions_see_the_same_in_both_engines(self):
        source = """set i /a, 'B c'/; parameter d(i) /a 1, 'b c' 2/; positive variable x(i); variable z; equation o, c(i);
o.. z =e= sum(i, d(i)*x(i)); c(i).. x(i) =g= d(i); model m /all/; option lp = simplex;
loop(i, d(i) = d(i) + 1; solve m using lp minimizing z;); scalar q; q = z.l;"""

        def run(solve, record):
            seen = []

            def solver(problem, name):
                seen.append((name, problem.equations[1].expr_text, problem.variables[1].full_name, dict(rt.ctx.params["d"].values)))
                return opengams.solve_problem(problem, name)

            def sink(rec):
                seen.append((rec.line, rec.result.primal, rec.problem.num_vars, dict(rt.ctx.vars["x"].level)))

            rt = opengams.GAMSRuntime(solve_callback=solver if solve else None, record_solve=sink if record else None)
            ctx = rt.run_source(source)
            last = ctx.models["m"].last_result
            return seen, len(ctx.solves), ctx.params["q"].values, last.solver_name, last.primal

        for solve, record in ((True, False), (False, True), (True, True)):
            with self.subTest(solve=solve, record=record):
                with backend("python"):
                    expected = run(solve, record)
                self.assertEqual(run(solve, record), expected)

    def test_functions_with_solves_in_the_background(self):
        source = """set k / 1*2 /; parameter h(k), r; variable x, z; equation e; e.. z =g= x; model m / all /;
            m.solveLink = %d;
            loop(k, x.lo = ord(k); solve m using lp min z; h(k) = m.handle; );
            repeat r = smin(k, handleStatus(h(k))); until r = 2;
            r = handleCollect(h('2')); display z.l; r = handleSubmit(h('1'));
            repeat r = handleStatus(h('1')); until r = 2;
            r = handleCollect(h('1')); display z.l;"""

        def run(link):
            asked, told = [], []

            def solver(problem, name):
                asked.append(max(v.lower for v in problem.variables))
                return replace(opengams.solve_problem(problem, name), message=f"mine {asked[-1]}")

            rt = opengams.GAMSRuntime(solve_callback=solver, record_solve=lambda rec: told.append((rec.line, rec.result.message)))
            ctx = rt.run_source(source % link)
            return sorted(asked), told, [s.result.message for s in ctx.solves], [d.data for d in ctx.displays]

        for link in (3, 6):
            with self.subTest(link=link):
                with backend("python"):
                    expected = run(link)
                self.assertEqual(run(link), expected)

    def test_solves_of_a_function_run_side_by_side(self):
        source = """set k / 1*3 /; scalar r, s; variable x, z; equation e; e.. z =g= x; model m / all /; x.lo = 1;
            option threadsAsync = %d; m.solveLink = 6; loop(k, solve m using lp min z;);
            s = handleStatus(1); r = readyCollect(m.handle, 0.01); put_utility 'log' / 'open';
            r = readyCollect(m.handle); r = handleCollect(m.handle);"""
        for limit in (1, 2):
            opened, together, begun, running = threading.Event(), threading.Barrier(limit), [], []

            class Gate(logging.Handler):
                def emit(self, record):
                    if record.getMessage() == "open":
                        opened.set()

            def solver(problem, name):
                begun.append(name)
                running.append(name)
                if len(begun) <= limit:
                    together.wait(20)  # for as many solves as the limit allows
                self.assertLessEqual(len(running), limit)
                self.assertTrue(opened.wait(20))  # the program goes on meanwhile
                running.pop()
                return opengams.solve_problem(problem, name)

            gate, logger = Gate(), logging.getLogger("opengams._backend")
            level = logger.level
            logger.addHandler(gate)
            logger.setLevel(logging.INFO)
            try:
                with self.subTest(limit=limit):
                    ctx = opengams.GAMSRuntime(solve_callback=solver).run_source(source % limit)
                    self.assertEqual([ctx.params[name].get(()) for name in "sr"], [1, 1])
            finally:
                logger.removeHandler(gate)
                logger.setLevel(level)

    def test_a_function_that_fails_in_the_background(self):
        class Own(Exception):
            pass

        def broken(problem, solver):
            raise Own("mine")

        def look(problem, solver):
            return rt.ctx.params

        head = "scalar s; " + LP.replace("solve ", "m.solveLink = %d; solve ", 1)
        rt = opengams.GAMSRuntime(solve_callback=broken)
        ctx = rt.run_source(head % 3 + "s = readyCollect(m.handle); s = 10*handleStatus(m.handle) + handleCollect(m.handle); execError = 0;")
        self.assertEqual((ctx.params["s"].get(()), ctx.solves), (30, []))
        self.assertIn("failed: mine", "".join(ctx.log))
        with self.assertRaisesRegex(Own, "mine"):  # here the program waits for the solve
            opengams.GAMSRuntime(solve_callback=broken).run_source(head % 7)
        rt = opengams.GAMSRuntime(solve_callback=look)
        with self.assertRaisesRegex(NotSupportedError, "cannot read rt.ctx"):
            rt.run_source(head % 7)
        self.assertIn("s", rt.ctx.params)

    def test_the_result_is_checked_on_the_equation_as_written(self):
        source = """scalar big / 1e16 /; variables x, z; equations o, e; o.. z =e= x; e.. x =e= %s; x.lo = -9; x.up = 9;
            model m / all /; m.solveLink = %d; solve m using lp min z;"""
        problems = []

        def keep(problem, solver):
            problems.append(problem)
            return opengams.solve_problem(problem, solver)

        for link in (0, 7):
            result = opengams.GAMSRuntime(solve_callback=keep).run_source(source % ("(big + 1) - big", link)).solves[0].result
            self.assertEqual(result.model_status.value, 6, link)
        problems.append(opengams.run_gams(source % ("(big + 1) - big", 0)).solves[0].problem)
        for problem in problems:  # also after the program
            self.assertEqual(opengams.solve_problem(copy.deepcopy(problem)).model_status.value, 6)
        # Whoever changes a row means the changed one
        problem = opengams.run_gams(source % ("1 + 1e-6 - 1", 0)).solves[0].problem
        row = problem.equations[1]
        self.assertIsNotNone(row.exact)
        problem.equations[1] = replace(row, rhs=row.rhs + 3)
        self.assertAlmostEqual(opengams.solve_problem(problem).objective_value, 3.000001)

    def test_a_changed_problem_is_solved_as_it_was_given(self):
        source = """variables z, x, y; equations cost, fixx, fixy; cost.. z =e= %s; fixx.. x =e= 1; fixy.. y =e= 4;
            model m / all /; solve m using %s min z;"""

        def made(text, kind="lp"):
            problem = opengams.run_gams(source % (text, kind), check_only=True).solves[0].problem
            row = next(eq for eq in problem.equations if eq.symbol == "cost")
            return problem, row, {v.symbol: v.col for v in problem.variables}

        for mode in ("rust", "python"):
            for again in ("rust", "python"):
                with self.subTest(made=mode, solved=again):
                    with backend(mode):
                        problem, row, at = made("x + x + y")
                        curved, square, where = made("x*x + y - y + 1e16 - 1e16", "nlp")
                    self.assertTrue(row.is_as_made())
                    self.assertTrue(copy.deepcopy(curved).equations[square.row].is_as_made())
                    row.linear_coeffs[at["x"]], row.linear_coeffs[at["y"]] = -1.0, -2.0
                    self.assertFalse(row.is_as_made())
                    with backend(again):
                        result = opengams.solve_problem(problem)
                        self.assertEqual((result.model_status.value, result.objective_value), (1, 9))
                        if importlib.util.find_spec("opengams_ipopt"):
                            self.assertAlmostEqual(opengams.solve_problem(curved).objective_value, 1, 6)
                    # A function of the caller counts more than the expression
                    z, x = where["z"], where["x"]
                    square.nl_eval = lambda t: (t[z] - 2 * t[x] ** 2, {z: 1.0, x: -4 * t[x]})
                    self.assertFalse(square.is_as_made())
                    if again == "rust":
                        with backend(again), self.assertRaisesRegex(NotSupportedError, "cost is evaluated by a Python function of its own"):
                            opengams.solve_problem(curved)
                    else:
                        with backend(again):
                            self.assertNotIn(opengams.solve_problem(curved).model_status.value, (1, 2))

        for mode in ("rust", "python"):  # a number within the expression
            with self.subTest(made=mode), backend(mode):
                problem, row, at = made("3*sqr(x + y) + y - y", "nlp")
                self.assertTrue(row.is_as_made())
                number = next(node for node in row.nl_node._post_order() if type(node).__name__ == "NLConst" and node.value == 3)
                number.value = 4
                self.assertFalse(row.is_as_made())
                with backend("rust"):
                    self.assertAlmostEqual(opengams.solve_problem(problem).objective_value, 100)

    def test_a_problem_with_one_branch_of_ifthen_is_refused(self):
        source = """variables z, x; equations e, f; e.. z =e= ifthen(x > 0.5, 10, 20); f.. x =e= 1;
            model m / all /; solve m using dnlp min z;"""
        with backend("rust"):
            problem = opengams.run_gams(source, check_only=True).solves[0].problem
        for action in (opengams.solve_problem, opengams.DEFAULT_REGISTRY.solve, export_cplex_lp, export_mps):
            for mode in ("rust", "python"):
                with backend(mode), self.assertRaisesRegex(NotSupportedError, "only the branch for the starting levels"):
                    action(copy.deepcopy(problem))

    def test_a_doubt_about_a_row_that_was_left_out_stays_with_the_problem(self):
        source = """variables z, x; equations e, f; e.. z =e= 3; f.. x =e= %s; x.fx = 1;
            model m / all /; m.holdfixed = 1; solve m using lp min z;"""
        for text, expected in (("ifthen(1e16 + 1 - 1e16 > 0, 2, 3)", 6), ("ifthen(1e16 + 1 - 1e16 > 0, 1, 1)", 7)):
            for mode in ("rust", "python"):
                with backend(mode):
                    record = opengams.run_gams(source % text).solves[0]
                statuses = [record.result.model_status.value]
                for again in ("rust", "python"):
                    with backend(again):
                        statuses.append(opengams.solve_problem(record.problem).model_status.value)
                with self.subTest(text, mode=mode):
                    self.assertEqual(statuses, [expected] * 3)
                    for export in (export_cplex_lp, export_mps) if expected == 6 else ():
                        with self.assertRaisesRegex(SolverError, "f has only fixed variables and does not hold"):
                            export(record.problem)

    def test_a_fixed_price_takes_the_branch_that_an_assignment_takes(self):
        source = """variables z, x; equations e; e.. z =e= ifthen((1 - x/49)*1e15 > 0.05, 10, 20); x.fx = 49;
            model m / all /; m.holdfixed = 1; solve m using dnlp min z; scalar r; r = ifthen((1 - x.l/49)*1e15 > 0.05, 10, 20);"""
        with backend("rust"):
            for text in (source, source.replace("x/49", "x*(1/49)").replace("x.l/49", "x.l*(1/49)")):
                ctx = opengams.run_gams(text)
                self.assertEqual(ctx.vars["z"].level[()], ctx.params["r"].get(()))

    def test_fixed_values_in_functions_with_holdfixed(self):
        source = """variables x, y, z; equations e, o; x.fx = -2; y.l = 1; e.. y =e= %s; o.. z =e= sqr(y - 1);
            model m / all /; m.holdfixed = %d; solve m using dnlp min z;"""
        for text, expected in (
            ("power(x, 2)", 4), ("power(x, 3)", -8), ("power(x, -3)", -0.125), ("power(x, 0)", 1), ("0.5*power(0.5*x, 3)", -0.5), ("sqr(x)", 4),
            ("x**2", 4), ("x**3", -8), ("rPower(x, 2)", 4), ("signpower(x, 3)", -8), ("rPower(-x, 3)", 8), ("abs(x)", 2), ("max(x, -3)", -2), ("min(x, 1)", -2), ("x*x", 4), ("2**x", 0.25),
        ):
            for hold in (0, 1):
                for mode in ("rust", "python"):
                    with self.subTest(text, hold=hold, mode=mode), backend(mode):
                        self.assertAlmostEqual(opengams.run_gams(source % (text, hold)).vars["y"].level[()], expected)
        for mode in ("rust", "python"):
            for hold in (0, 1):
                with self.subTest(hold=hold, mode=mode), backend(mode):
                    for base in ("x", "-x", "y"):
                        with self.assertRaisesRegex(EvaluationError, r"power\(x,0.5\): the exponent must be an integer"):
                            opengams.run_gams(source % (f"power({base}, 0.5)", hold))
                    try:  # no value at all
                        status = opengams.run_gams(source % ("x**2.5", hold)).solves[0].result.model_status.value
                    except EvaluationError as error:
                        self.assertIn("negative base", str(error))
                    else:
                        self.assertNotIn(status, (1, 2, 7))

    def test_an_earlier_program_without_symbols_counts(self):
        def after(first, second):
            with tempfile.TemporaryDirectory() as folder:
                rt = opengams.GAMSRuntime(base_dir=folder)
                rt.run_source(first)
                ctx = rt.run_source(second)
                out = Path(folder, "out.txt")
                return {k: p.values for k, p in ctx.params.items()}, ctx.options, out.read_text() if out.exists() else ""

        for first, second in (
            ("execseed = 123;", "scalar r, s; r = execseed; s = uniform(0, 1);"),
            ("file f / out.txt /; f.nd = 5; put f; put 1.5 /;", "put 2.5 /; putclose;"), ("option seed = 7;", "scalar r; r = uniform(0, 1);"),
            ("option optcr = 0.3, decimals = 1;", "scalar r; r = 1;"), ("acronym low;", "scalar r; r = low; r = (r = low);"),
        ):
            with self.subTest(first):
                with backend("python"):
                    expected = after(first, second)
                with backend("rust"):
                    self.assertEqual(after(first, second), expected)

    def test_data_before_the_first_program_keep_the_options_of_the_call(self):
        for given in (False, True):
            with self.subTest(given=given), tempfile.TemporaryDirectory() as folder:
                rt = opengams.GAMSRuntime(base_dir=folder, gams_args={"sp": "1", "optcr": "0.025"})
                if given:
                    rt.ctx.params["p"] = ParamSymbol("p", [], values={(): 3.0})
                ctx = rt.run_source(("" if given else "scalar p / 3 /;") + LP.replace("3", "p"))
                self.assertEqual(ctx.options["optcr"], 0.025)
                self.assertTrue(Path(folder, "m_p.gdx").exists())
                rt.run_source("option optcr = 0.5;")  # from here on the program decides
                self.assertEqual(rt.run_source("scalar q; q = 1;").options["optcr"], 0.5)

    def test_an_error_of_the_callers_function_reaches_the_caller(self):
        class Own(Exception):
            pass

        def broken(problem, solver):
            raise Own("mine")

        for callback in (dict(solve_callback=broken), dict(record_solve=lambda rec: broken(rec, None))):
            rt = opengams.GAMSRuntime(**callback)
            with self.assertRaisesRegex(Own, "mine"):
                rt.run_source("scalar a; a = 4; " + LP + " a = 5;")
            self.assertEqual(rt.ctx.params["a"].get(()), 4)
        rt = opengams.GAMSRuntime(solve_callback=lambda problem, solver: opengams.SolveResult(
            "own", opengams.SolveStatus.NORMAL_COMPLETION, opengams.ModelStatus.OPTIMAL, primal=[1.0] * 9))
        with self.assertRaisesRegex(OpenGAMSError, "returned 9 primal for 1"):
            rt.run_source(LP)

    def test_a_function_cannot_change_the_program(self):
        def look(rec):
            for name in ("x", "e"):
                export_symbol_csv(rt.ctx, name)

        source = "set i /a, b/; variable x(i), z; equation e; x.lo(i) = 1; x.up(i) = 5; e.. z =e= sum(i, x(i)); " \
                 "model m /all/; solve m using lp minimizing z;"
        rt = opengams.GAMSRuntime(record_solve=look)
        rt.run_source(source)

        def change(rec):
            rt.ctx.params["p"].set((), 7.0)

        rt = opengams.GAMSRuntime(record_solve=change)
        with self.assertRaisesRegex(NotSupportedError, "changed the symbols"):
            rt.run_source("scalar p; p = 2; " + source)

    def test_an_empty_recorder_is_used(self):
        class Records(list):
            __call__ = list.append

        records = Records()
        self.assertEqual(opengams.GAMSRuntime(record_solve=records).run_source(LP).solves, [])
        self.assertEqual([rec.result.objective_value for rec in records], [3])

    def test_programs_go_on_with_the_context(self):
        first = """set i /b, a/; alias (i, j); parameter d(i) /a 1, b 2/; positive variable x(i); variable z;
equation o, c(i); o.. z =e= sum(i, d(i)*x(i)); c(i).. x(i) =g= d(i); model m /all/;
file f /out.txt/; f.pw = 90; scalar r; r = uniform(0, 1); option optcr = 0.25; solve m using lp minimizing z;"""
        second = "d(j) = d(j) + r; r = normal(0, 1); solve m using lp minimizing z; file f /out.txt/; put f, z.l; scalar w; w = f.pw; display d;"

        def run(folder):
            rt = opengams.GAMSRuntime(base_dir=folder)
            ctx = rt.run_source(first)
            ctx.params["d"].set(("a",), 4.0)  # the caller's change counts
            copies = [copy.deepcopy(rt) for _ in range(2)]
            copies[1].ctx.params["d"].set(("b",), 9.0)
            out = []
            for each in (rt, *copies):
                self.assertIs(each.run_source(second), each.ctx)
                state = each.ctx
                out.append((
                    [rec.result.objective_value for rec in state.solves], dict(state.params["r"].values), dict(state.params["w"].values),
                    dict(state.vars["x"].level), state.options["optcr"], len(state.displays), sorted(state.initial_params),
                    Path(folder, "out.txt").read_text(),
                ))
            self.assertIs(rt.ctx, ctx)
            with self.assertRaisesRegex(EvaluationError, "already defined"):
                rt.run_source("o.. z =e= 1;")
            with self.assertRaisesRegex(EvaluationError, "Domain violation"):
                rt.run_source("d('c') = 1;")
            out.append(rt.run_source("$onMultiR\no.. z =e= 1; r = z.l; solve m using lp minimizing z;").solves[-1].result.objective_value)
            return out

        with tempfile.TemporaryDirectory() as folder:
            with backend("python"):
                expected = run(folder)
            self.assertEqual(run(folder), expected)

    def test_a_program_goes_on_only_in_the_engine_of_the_first(self):
        rt = opengams.GAMSRuntime()
        rt.run_source("scalar a /1/;")
        for mode in ("python", "auto"):
            with backend(mode), self.assertRaisesRegex(NotSupportedError, "ran in the Rust engine"):
                rt.run_source("a = 2;" if mode == "python" else "execseed = 1e21;")
        self.assertEqual(rt.run_source("a = a + 1;").params["a"].get(()), 2)

    def test_options_and_symbols_set_before_the_first_program(self):
        rt = opengams.GAMSRuntime()
        rt.ctx.options["decimals"] = 7
        rt.ctx.params["p"] = ParamSymbol("p", [], values={(): 3.0})
        ctx = rt.run_source("scalar q; q = p + 1; display q;")
        self.assertEqual((ctx.params["q"].get(()), ctx.displays[0].decimals), (4, 7))

    def test_trusted_host_and_disabled_exec(self):
        with tempfile.TemporaryDirectory() as folder:
            source = "execute 'echo once >> out.txt';"
            with self.assertRaises(EvaluationError):
                opengams.run_gams(source, base_dir=folder)
            opengams.run_gams(source, base_dir=folder, allow_exec=True)
            self.assertEqual(Path(folder, "out.txt").read_text().strip(), "once")
            src = """scalar a /42/, b;
embeddedCode Python:
gams.set('b', [next(iter(gams.get('a'))) + 1])
endEmbeddedCode b;"""
            self.assertEqual(opengams.run_gams(src, base_dir=folder, allow_exec=True).params["b"].get(()), 43)


@unittest.skipUnless(WHEEL, "install opengams-fast for integration tests")
class PythonModels(unittest.TestCase):
    """Models of opengams.api and finished problems in both engines."""

    def setUp(self):
        self.addCleanup(_native_client.close)
        c = self.c = opengams.Container()
        self.i = opengams.Set(c, "i", ["a", "b c"])
        self.x = opengams.Variable(c, "x", domain=[self.i], type="positive")
        self.z = opengams.Variable(c, "z")
        self.need, self.goal = opengams.Equation(c, "need", domain=[self.i]), opengams.Equation(c, "goal")
        self.need.define(lambda i: self.x[i] >= (2 if i == "a" else 3))
        self.goal.define(self.z == opengams.Sum(self.x[i] for i in self.i))

    def both(self, solve):
        """The answer of Rust, which must be that of Python; the Python engine may not help."""
        with backend("python"):
            expected = solve()
        with backend("rust"), patch("opengams.solvers.registry.SolverRegistry.solve", side_effect=AssertionError):
            found = solve()
        self.assertEqual((found.model_status, found.solve_status), (expected.model_status, expected.solve_status))
        for name in ("primal", "duals", "reduced_costs", "equation_levels"):
            a, b = getattr(found, name), getattr(expected, name)
            self.assertEqual(len(a), len(b), name)
            for x, y in zip(a, b):
                self.assertAlmostEqual(x, y, 5, name)
        if expected.objective_value is not None:
            self.assertAlmostEqual(found.objective_value, expected.objective_value, 5)
        return found

    def test_linear_model(self):
        result = self.both(lambda: opengams.Model(self.c, "m", problem="lp", objective=self.z).solve())
        self.assertAlmostEqual(result.objective_value, 5)
        self.assertAlmostEqual(self.x.l["b c"], 3)

    def test_a_variable_that_cancels_out(self):
        gone = opengams.Variable(self.c, "gone")
        self.goal.define(self.z == self.x["a"] + self.x["b c"] + 1e3 + gone - gone)
        self.assertAlmostEqual(
            self.both(lambda: opengams.Model(self.c, "m", problem="lp", objective=self.z).solve()).objective_value, 1005)

    def test_a_bounded_variable_that_cancels_out_of_a_complementarity_model(self):
        gone = opengams.Variable(self.c, "gone")
        gone.lo[()], gone.up[()] = 1, 5
        self.need.define(lambda i: gone - gone + self.x[i]**2 >= 4)
        self.both(lambda: opengams.Model(self.c, "m", problem="mcp", matches={self.need: self.x}).solve())
        self.assertAlmostEqual(self.x.l["a"], 2)

    def test_nonlinear_model_from_its_level(self):
        self.goal.define(self.z == (self.x["a"] - 4)**2 + opengams.exp(self.x["b c"] - 3) - self.x["b c"] / (1 + self.x["a"]))
        self.x.l["a"] = 5
        self.both(lambda: opengams.Model(self.c, "m", problem="nlp", objective=self.z).solve())

    def test_finished_problems(self):
        for source in (
            "Positive Variable x; Equation f; f.. x*x + x =g= 6; x.l = 1; Model m /f.x/; Solve m using mcp;",
            "Variable x, y; Equation a, b; a.. x*y =e= 6; b.. x - y =e= 1; x.l = 2; y.l = 2; Model m /all/; Solve m using cns;",
            "Integer Variable n; n.up = 9; Variable z; Equation e, f; e.. z =e= 3*n; f.. 2*n =g= 5; Model m /all/; Solve m using mip min z;",
            "Variable x, z; Equation e, f; e.. z =e= x; f.. x + 1 =l= 0; x.lo = 0; Model m /all/; Solve m using lp min z;",
        ):
            with self.subTest(source):
                with backend("python"):
                    problem = opengams.run_gams(source).solves[-1].problem
                self.both(lambda: opengams.solve_problem(problem))

    def test_messages_name_the_users_symbols(self):
        from opengams._native_solve import renamed

        with backend("python"):
            problem = opengams.run_gams("Variable z, y(*); Equation e; e.. z =e= y('b c'); Model m /e/; Solve m using lp min z;").solves[0].problem
        self.assertEqual(renamed("r0 at v1, not v9 or rv0", problem), f"e at {problem.variables[1].full_name}, not v9 or rv0")

    def test_options_of_ipopt(self):
        with backend("python"):
            problem = opengams.run_gams("Variable x, z; Equation e; e.. z =e= sqr(x - 1); Model m /e/; Solve m using nlp min z;").solves[0].problem

        def tuned(**options):
            return replace(problem, options={**problem.options, "ipopt_options": options})

        seen = set()
        for options in (dict(tol=1e-10, constr_viol_tol=1e-10), dict(mu_init=1e-6), dict(max_iter=2),
                        dict(mu_strategy="adaptive", BOUND_RELAX_FACTOR=1e-8), dict(hessian_approximation="limited-memory")):
            with self.subTest(options):
                with backend("python"):
                    expected = opengams.solve_problem(tuned(**options))
                with backend("rust"):
                    result = opengams.solve_problem(tuned(**options))
                self.assertAlmostEqual(result.objective_value, 0)
                self.assertEqual(result.model_status, expected.model_status)
                if "max_iter" not in options:  # then the second solver goes on
                    self.assertEqual(result.iterations, expected.iterations)
                seen.add(result.iterations)
        self.assertGreater(len(seen), 1)
        for option in (dict(nosuch=1), dict(tol=1), dict(mu_strategy="wrong"), dict(tol=True)):
            with self.subTest(option):
                name, = option
                with backend("rust"), self.assertRaisesRegex(NotSupportedError, name):
                    opengams.solve_problem(tuned(**option))
                with backend("auto"), contextlib.redirect_stderr(io.StringIO()) as log:
                    with self.assertRaisesRegex((OpenGAMSError, TypeError), f"(rejected )?option '{name}'"):
                        opengams.solve_problem(tuned(**option))
                self.assertRegex(log.getvalue(), "^OpenGAMS: using Python .*IPOPT option")

    def test_an_option_that_can_crash_ipopt_is_refused(self):
        with backend("python"):
            problem = opengams.run_gams("Variable x, z; Equation e; e.. z =e= sqr(x - 1); Model m /e/; Solve m using nlp min z;").solves[0].problem
        for mode in ("python", "rust", "auto"):
            for name in ("dependency_detector", "resto.Dependency_Detector"):
                with self.subTest(mode=mode, name=name), backend(mode):
                    with self.assertRaisesRegex(OpenGAMSError, f"{name} is not allowed"):
                        opengams.solve_problem(replace(problem, options={**problem.options, "ipopt_options": {name: "mumps"}}))
            with self.subTest(mode=mode), backend(mode):
                result = opengams.solve_problem(replace(problem, options={**problem.options, "ipopt_options": {"dependency_detector": "none"}}))
                self.assertAlmostEqual(result.objective_value, 0)

    def test_an_ipopt_opt_in_the_current_folder_is_not_read(self):
        source = "option nlp = ipopt; Variable x, z; Equation e; e.. z =e= exp(x) - 2*x; Model m /e/; Solve m using nlp min z;"
        before = os.getcwd()
        with tempfile.TemporaryDirectory() as folder:
            try:
                os.chdir(folder)
                for text in ("max_iter 0\n", "nosuch 1\n"):
                    Path("ipopt.opt").write_text(text, encoding="utf-8")
                    for mode in ("python", "rust"):
                        with self.subTest(text=text, mode=mode), backend(mode):
                            result = opengams.run_gams(source).solves[0].result
                            self.assertEqual((result.solve_status, result.model_status), (1, 2))
            finally:
                os.chdir(before)

    def test_a_flat_point_is_marked(self):
        # Rust sees from the expression that x**4 is convex, so nothing was only
        # sampled there. The other two are flat at 0 and not convex.
        for cost, python, rust in (
            ("power(x, 2)", False, False),
            ("power(x, 4)", True, False),
            ("power(x, 4)*(2 + sin(x))", True, True),
            ("1 - exp(-power(x, 4))", True, True),
        ):
            source = f"Variable x, z; Equation e; e.. z =e= {cost}; Model m /e/; Solve m using nlp min z;"
            for mode, flat in (("python", python), ("rust", rust)):
                with self.subTest(cost=cost, mode=mode), backend(mode):
                    self.assertIs(opengams.run_gams(source).solves[0].result.degenerate, flat)


class StartTests(unittest.TestCase):
    def test_a_parsed_program_is_outdated(self):
        from opengams.lang.parser import parse_gams

        with self.assertWarnsRegex(DeprecationWarning, "run_source") as seen:
            opengams.GAMSRuntime().run_program(parse_gams("Scalar a;"))
        self.assertEqual(seen.filename, __file__)
        with warnings.catch_warnings(), backend("python"):
            warnings.simplefilter("error")
            opengams.run_gams("Scalar a;")

    def test_the_command_line_loads_no_python_engine(self):
        code = (
            "import sys, opengams.cli, opengams.doctor, opengams.manage, opengams.gdx.ogdx, opengams._native_results\n"
            "print([n for n in ('evaluator', 'parser', 'preprocessor', 'compile_check', 'runtime') if 'opengams.lang.' + n in sys.modules])"
        )
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=Path(__file__).parents[1])
        self.assertEqual(out.stdout.strip(), "[]", out.stderr)

    def test_all_public_names_load_on_first_use(self):
        code = (
            "import opengams\n"
            "from opengams import *\n"
            "assert all(hasattr(opengams, n) for n in opengams.__all__) and opengams.solvers.registry\n"
            "assert opengams.lang.runtime.GAMSRuntime and opengams.gdx.binary and opengams.solvers.ipopt and opengams.reporting.listing\n"
            "assert not hasattr(opengams.lang, 'nothing')\n"
            "assert not hasattr(opengams, 'nothing') and not hasattr(opengams, '__main__')\n"
            "print(run_gams('Scalar a /2/;').params['a'].get(()))"
        )
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=Path(__file__).parents[1])
        self.assertEqual(out.stdout.strip(), "2.0", out.stderr)
