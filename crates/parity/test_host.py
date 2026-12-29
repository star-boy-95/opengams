"""Contract for the trusted host's nested command dispatch."""

import unittest
from unittest.mock import patch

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
        self.assertEqual(session.handle({**request, "job": "jobterminate"}), {"code": -9})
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
