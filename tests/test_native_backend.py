"""Backend policy tests also run with a standard-library-only installation."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import opengams
from opengams import _backend, _native_client
from opengams.doctor import _check_engine
from opengams.errors import EvaluationError, NotSupportedError, OpenGAMSError
from opengams.studio.server import handle_run_request

WHEEL = importlib.util.find_spec("opengams_fast") is not None
DIAGNOSTIC = {"kind": "EvaluationError", "message": "original", "line": 3, "col": 0, "file": "inner.inc", "chain": [["main.gms", 2]]}
LP = "variable z; equation e; e.. z=g=3; model m/all/; solve m using lp min z;"


def backend(mode):
    return patch.dict(os.environ, OPENGAMS_BACKEND=mode)


class Selection(unittest.TestCase):
    def test_default_and_configuration(self):
        with patch.dict(os.environ), patch.dict(sys.modules, opengams_fast=None):
            os.environ.pop("OPENGAMS_BACKEND", None)
            self.assertEqual(_backend.select(), ("python", None))
            self.assertIn(f"Python {opengams.__version__}", _check_engine().summary)
            with backend("auto"):
                self.assertEqual(opengams.run_gams("scalar x /2/;").params["x"].get(()), 2)
            with backend("rust"):
                self.assertEqual(_check_engine().status, "fail")
                with self.assertRaisesRegex(OpenGAMSError, "Install opengams-fast"):
                    opengams.run_gams("")
            with backend("native"), self.assertRaisesRegex(OpenGAMSError, "python, rust or auto"):
                opengams.run_gams("")

    def test_auto_unavailable_reports_import_reason(self):
        for module, reason in ((None, "opengams_fast"), (object(), "incompatible")):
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
            for callback in ("record_solve", "solve_callback"):
                opengams.GAMSRuntime(**{callback: lambda *a: None}).run_source("scalar x;")
            for value in (float("inf"), float("nan")):
                opengams.run_gams("scalar a /1/;", param_overrides={"a": value})
            lines = log.getvalue().splitlines()
            self.assertEqual(len(lines), 5)
            for reason, line in zip(["continuing runtime"] + ["custom callbacks"] * 2
                                    + ["unsupported input"] * 2, lines):
                self.assertIn(f"using Python ({reason}", line)

    def test_version_gate(self):
        for abi, version in ((1, opengams.__version__), (3, "wrong")):
            fake = SimpleNamespace(ABI_VERSION=abi, __version__=version)
            with patch.dict(sys.modules, opengams_fast=fake), backend("auto"):
                self.assertEqual(_backend.select(), ("auto", None))
                with backend("rust"), self.assertRaisesRegex(OpenGAMSError, "incompatible"):
                    _backend.select()

    def test_platform_verification_limits(self):
        engine = SimpleNamespace(HAS_MPFR=False, __version__=opengams.__version__)
        with patch.object(_backend, "select", return_value=("rust", engine)):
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
            call.return_value = {"unsupported": DIAGNOSTIC}
            self.assertEqual(opengams.run_gams(source).params["x"].get(()), 17)
            opts = json.loads(call.call_args.args[1])["options"]
            self.assertFalse(opts["allow_file_io"] or opts["allow_exec"])
            call.return_value = {"error": DIAGNOSTIC}
            with self.assertRaises(EvaluationError) as caught:
                opengams.run_gams(source)
            self.assertEqual(caught.exception.include_chain, (("main.gms", 2),))
            call.side_effect = OpenGAMSError("worker failed")
            with self.assertRaisesRegex(OpenGAMSError, "worker failed"):
                opengams.run_gams(source)
        with patch.object(_backend, "select", return_value=("rust", object())), patch.object(
            _backend, "invoke", return_value={"unsupported": DIAGNOSTIC}
        ), self.assertRaisesRegex(NotSupportedError, "Rust engine unsupported"):
            opengams.run_gams(source)

    def test_auto_external_before_execution(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(
            _backend, "select", return_value=("auto", object())
        ), patch.object(_backend, "invoke", side_effect=AssertionError("speculative execution")):
            opengams.run_gams("execute 'echo once >> note.txt';", base_dir=folder, allow_exec=True)
            self.assertEqual(Path(folder, "note.txt").read_text().strip(), "once")

    def test_malformed_worker_reply(self):
        with (
            patch("subprocess.run", return_value=SimpleNamespace(returncode=0, stdout=b"{}")),
            self.assertRaisesRegex(OpenGAMSError, "Invalid Rust worker reply"),
        ):
            _backend.invoke(SimpleNamespace(__file__=__file__), "{}", None)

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

    def test_linked_inputs_are_not_staged(self):
        from opengams._native_files import snapshot

        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as work:
            # Match the dispatcher. macOS /var and Windows short temp
            # names can point to the same folder under a different spelling.
            root, stage = Path(folder).resolve(), Path(work).resolve()
            (root / "file").touch()
            os.link(root / "file", root / "alias")
            with self.assertRaisesRegex(OSError, "link or special file"):
                snapshot(root, stage)

    def test_publish_rolls_back(self):
        from opengams._native_files import publish, snapshot

        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as work:
            # Match the dispatcher. macOS /var and Windows short temp
            # names can point to the same folder under a different spelling.
            root, stage = Path(folder).resolve(), Path(work).resolve()
            for name in ("first", "second"):
                (root / name).write_text("before")
            before = snapshot(root, stage)
            for name in ("first", "second"):
                (stage / name).write_text("after")
            replace = os.replace
            calls = []

            def fail_second(src, dest):
                calls.append(dest)
                if len(calls) == 2:
                    raise OSError("failed")
                replace(src, dest)

            with patch("os.replace", fail_second), self.assertRaisesRegex(OSError, "failed"):
                publish(root, stage, before)
            self.assertEqual([x.read_text() for x in root.iterdir()], ["before", "before"])
            (root / "first").write_text("concurrent")
            with self.assertRaisesRegex(OSError, "output changed"):
                publish(root, stage, before)


@unittest.skipUnless(WHEEL, "install opengams-fast for integration tests")
class Native(unittest.TestCase):
    def setUp(self):
        mode = backend("rust")
        mode.start()
        self.addCleanup(mode.stop)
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
        opengams.run_gams(LP)
        self.assertIsNone(_native_client._idle)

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

    def test_peak_memory_and_background_calls_use_fresh_processes(self):
        from concurrent.futures import ThreadPoolExecutor

        opengams.run_gams("* heapsize\nscalar n;")
        self.assertIsNone(_native_client._idle)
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

    def test_auto_comments_and_noncommand_utilities_stay_native(self):
        with tempfile.TemporaryDirectory() as folder, backend("auto"), patch.object(
            _backend, "fallback", side_effect=AssertionError
        ), patch.object(_backend, "invoke", wraps=_backend.invoke) as attempt:
            ctx = opengams.run_gams(
                "* execute shell stdin $call embeddedcode\n"
                "put_utility 'log' / 'hello'; scalar n /2/;",
                base_dir=folder, allow_exec=True,
            )
            self.assertIn("hello", ctx.log)
            self.assertFalse(json.loads(attempt.call_args.args[1])["options"]["attach_host"])

    def test_auto_command_utility_still_selects_python_first(self):
        with backend("auto"), patch.object(_backend, "invoke", side_effect=AssertionError), patch(
            "sys.stderr", new_callable=io.StringIO
        ) as log:
            rt = opengams.GAMSRuntime(allow_exec=True)
            self.assertIsNone(_backend.run(rt, "* shell\nput_utility 'exec' / 'echo once';"))
            self.assertIn(":2 using Python (external effect)", log.getvalue())

    def test_expanded_absolute_paths_use_the_staged_tree(self):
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

    def test_staged_paths_cannot_escape(self):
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
                with self.assertRaisesRegex(NotSupportedError, "cannot stage"):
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
    def test_windows_staged_path_spellings(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            for parent in (root.as_posix(), str(root).swapcase(), "\\\\?\\" + str(root)):
                with self.subTest(parent=parent):
                    out = root / "note.txt"
                    opengams.run_gams(f"$echo once > '{parent}\\note.txt'", base_dir=root)
                    self.assertEqual(out.read_text().strip(), "once")
                    out.unlink()

    def test_auto_staged_reads_loops_and_solves(self):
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
                self.assertIn(":3", log.getvalue())
            self.assertEqual(target.read_text().splitlines(), ["before", "once"])
            with backend("auto"), self.assertRaises(EvaluationError):
                opengams.run_gams("$echo error >> note.txt\nabort 'stop';", base_dir=folder)
            self.assertEqual(target.read_text().splitlines(), ["before", "once", "error"])

    def test_indirect_command_only_gets_python_host(self):
        with tempfile.TemporaryDirectory() as folder, backend("auto"):
            Path(folder, "child.inc").write_text("execute 'echo once >> out.txt';")
            with patch("sys.stderr", new_callable=io.StringIO) as log:
                opengams.run_gams("$include child.inc", base_dir=folder, allow_exec=True)
                self.assertIn("child.inc:1", log.getvalue())
            self.assertEqual(Path(folder, "out.txt").read_text().strip(), "once")

    def test_auto_pure_job_uses_native(self):
        with backend("auto"), patch("opengams.lang.runtime.parse_gams", side_effect=AssertionError):
            ctx = opengams.run_gams("set i /One,Two/; parameter p(i); p(i)=ord(i); display i,p;")
        self.assertEqual(ctx.spell(("one",)), ("One",))
        self.assertEqual(ctx.displays[1].data, {("one",): 1, ("two",): 2})

    def test_label_spelling_and_special_values(self):
        ctx = opengams.run_gams("set i /'Ä','ä'/; variable x(i); x.l('Ä')=inf; display x.l;")
        self.assertEqual(list(ctx.labels.values()), ["Ä", "ä"])
        self.assertTrue(ctx.vars["x"].level.special)
        self.assertEqual(ctx.displays[0].data[("Ä",)], float("inf"))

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
            with patch("opengams.cli.parse_gams", side_effect=AssertionError):
                self.assertEqual(main(["export", str(model), "--format", "json", "-o", str(root / "out.json")]), 0)
            self.assertEqual((root / "calls.txt").read_text().splitlines(), ["once"])
            self.assertTrue(json.loads((root / "out.json").read_text()))

    def test_doctor_and_studio(self):
        self.assertIn(f"Rust {opengams.__version__}", _check_engine().summary)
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
