"""Contract for the trusted host's nested command dispatch."""

import unittest
from unittest.mock import patch

from crates.host import Session


class CommandTests(unittest.TestCase):
    def command(self, text):
        return Session(None).handle({"command": text, "compile": False, "env": {}})

    @patch("opengams._native_host.run_command", side_effect=AssertionError)
    @patch("opengams._native_host.find_file", return_value=None)
    def test_missing_model_never_reaches_a_shell(self, _find, _run):
        for text in ("gams absent.gms", "=GAMS.EXE absent.gms > result.txt"):
            reply = self.command(text)
            self.assertEqual(reply["error"], "gams: file not found: absent.gms")
            self.assertEqual(reply["offset"], 0)

    @patch("opengams._native_host.run_command", side_effect=AssertionError)
    @patch("opengams._native_host.find_file", return_value="child.gms")
    def test_valid_model_requires_a_worker_even_with_redirection(self, _find, _run):
        reply = self.command('gams child.gms --arg=42 > "run log"')
        self.assertIn("nested model", reply["unsupported"])
