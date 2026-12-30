"""Contract for the trusted host's nested command dispatch."""

import unittest
from unittest.mock import patch

from reference_pin import selected

selected().load()

from crates.host import Session


class CommandTests(unittest.TestCase):
    def command(self, text):
        return Session(None).handle({"command": text, "compile": False, "env": {}})

    @patch("crates.host.run_command", side_effect=AssertionError)
    @patch("crates.host.find_file", return_value=None)
    def test_missing_model_never_reaches_a_shell(self, _find, _run):
        for text in ("gams absent.gms", "=GAMS.EXE absent.gms > result.txt"):
            reply = self.command(text)
            self.assertEqual(reply["error"], "gams: file not found: absent.gms")
            self.assertEqual(reply["offset"], 0)

    @patch("crates.host.run_command", side_effect=AssertionError)
    @patch("crates.host.find_file", return_value="child.gms")
    def test_valid_model_requires_a_worker_even_with_redirection(self, _find, _run):
        reply = self.command('gams child.gms --arg=42 > "run log"')
        self.assertIn("nested model", reply["unsupported"])

    @patch("crates.host.start_command")
    def test_async_status_and_stop_are_session_local(self, start):
        child = start.return_value
        child.pid = 45
        child.poll.return_value = None
        session = Session(None)
        self.assertEqual(
            session.handle({"start": "example", "compile": False, "env": {}}),
            {"pid": 45},
        )
        request = {"job": "jobkill", "pid": 45}
        self.assertIn("unsupported", Session(None).handle(request))
        self.assertIn("unsupported", session.handle({**request, "pid": 44}))
        child.kill.assert_not_called()
        self.assertEqual(session.handle(request), {"running": True})
        child.kill.assert_called_once_with()
        child.poll.return_value = -9
        self.assertEqual(
            session.handle({**request, "job": "jobterminate"}), {"code": -9}
        )
        child.terminate.assert_not_called()
        session.close()
        child.wait.assert_called_once_with()
        self.assertIn("unsupported", session.handle(request))

    @patch("crates.host.start_command", side_effect=AssertionError)
    @patch("crates.host.find_file", return_value="child.gms")
    def test_background_nested_model_never_reaches_a_shell(self, _find, _start):
        session = Session(None)
        self.assertIn(
            "unsupported",
            session.handle({"start": "gams child.gms", "compile": False, "env": {}}),
        )


class NestedTests(unittest.TestCase):
    def setUp(self):
        import contextlib
        import tempfile
        from pathlib import Path

        from crates.nested import Launcher

        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(contextlib.chdir(self.root))
        self.model = Path("child file.gms")
        self.model.write_text("scalar v /1/;display v;", encoding="utf-8")
        self.session = Session(None, launcher=Launcher(["/trusted/driver"], self.root))
        self.addCleanup(self.session.close)

    @patch("crates.nested.subprocess.run")
    def test_only_the_driver_and_data_cross_the_boundary(self, run):
        import json
        from pathlib import Path

        run.return_value.returncode = 2
        run.return_value.stderr = b"child failed\n"
        reply = self.session.handle(
            {
                "command": 'gams "child file.gms" --x="two words" --y= o="other.lst" > "log file"',
                "env": {"TEST_ADDED": "present", "TEST_DELETED": None},
            }
        )
        self.assertEqual(reply, {"code": 2, "output": "child failed"})
        self.assertEqual(Path("log file").read_bytes(), b"child failed\n")
        opts = run.call_args.kwargs
        self.assertNotIn("shell", opts)
        self.assertEqual(opts["env"]["TEST_ADDED"], "present")
        self.assertNotIn("TEST_DELETED", opts["env"])
        self.assertEqual(opts["args"][:2], ["/trusted/driver", "--nested"])
        model, listing, args, root = json.loads(opts["args"][2])
        self.assertEqual(model, str(self.model.resolve()))
        self.assertEqual(root, self.root)
        self.assertEqual(listing, str(Path("other.lst").resolve()))
        self.assertEqual(args, {"curdir": root, "--x": "two words", "--y": ""})

    @patch("crates.nested.subprocess.run", side_effect=AssertionError)
    def test_child_cannot_replace_the_source_or_escape_the_job(self, _run):
        for suffix in ('o="child file.gms"', "o=../outer.lst", "> ../outer.log"):
            reply = self.session.handle(
                {
                    "command": 'gams "child file.gms" ' + suffix,
                    "env": {},
                    "compile": False,
                }
            )
            self.assertIn("error", reply)
        self.assertEqual(self.model.read_text(), "scalar v /1/;display v;")

    @patch("crates.nested.subprocess.Popen")
    def test_nested_refusal_survives_async_poll(self, popen):
        from crates.nested import UNSUPPORTED

        popen.return_value.pid = 93
        popen.return_value.poll.return_value = UNSUPPORTED
        reply = self.session.handle({"start": 'gams "child file.gms"', "env": {}})
        self.assertEqual(reply, {"pid": 93})
        self.assertIn(
            "unsupported", self.session.handle({"job": "jobstatus", "pid": 93})
        )

    def test_child_of_a_child_uses_the_same_rust_worker(self):
        import sys
        from pathlib import Path

        from crates.nested import Launcher

        root = Path(__file__).resolve().parents[2]
        engine = root / "target/debug/ogrun"
        if not engine.is_file():
            self.skipTest("build ogrun for the nested integration test")
        command = [
            sys.executable,
            "-I",
            "-B",
            root / "crates/parity/trusted.py",
            "--trusted",
            "--engine",
            engine,
        ]
        self.session.launcher = Launcher(command, self.root)
        Path("json.py").write_text("raise SystemExit(44)", encoding="utf-8")
        self.model.write_text(
            "execute.checkErrorLevel 'gams inside --p=%p%';", encoding="utf-8"
        )
        Path("inside.gms").write_text("scalar x /%p%/; display x;", encoding="utf-8")
        result = self.session.handle(
            {"command": 'gams "child file.gms" --p=27', "env": {}, "compile": False}
        )
        self.assertEqual(result, {"code": 0, "output": ""})
        self.assertIn("27.000", Path("inside.lst").read_text(encoding="utf-8"))
        self.assertTrue(self.model.with_suffix(".lst").is_file())
