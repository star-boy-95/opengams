"""A solver library that ends the process of the Rust engine must not take the finished work with it."""

import contextlib
import io
import json
import os
import signal
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from opengams import _backend, _native_client, cli, run_gams
from opengams.errors import OpenGAMSError
from opengams.studio.server import handle_run_request

FIRST = """scalar a /3/; display a;
file f /open.txt/, g /closed.txt/; put g 'closed'; putclose g; put f 'first row' /;
variable y, w; equation e; e.. w =e= y + 1; y.lo = a; model first /e/; solve first using lp min w; put f 'y ' y.l:8:3 /;
"""
# It would run for many minutes
LONG = """
Set i / i1*i6 /, j / j1*j50 /; Parameter c(i,j), b(i); c(i,j) = uniformint(0,99); b(i) = floor(sum(j, c(i,j))/2);
Binary Variable x(j); Positive Variable s(i), t(i); Variable z; Equation q(i), o;
q(i).. sum(j, c(i,j)*x(j)) + s(i) - t(i) =e= b(i); o.. z =e= sum(i, s(i) + t(i));
Model Balance / q, o /; option resLim = 1000, optCr = 0; {before}
Solve Balance using mip minimizing z; {after}
"""


@contextlib.contextmanager
def crash(ready=lambda note: True):
    """End the engine as a memory error does, once a solve is noted that ``ready`` accepts."""
    workers, over, errors = [], threading.Event(), []

    class Worker(_native_client.Worker):
        def __init__(self, command):
            super().__init__(command)
            workers.append(self)

    def end():
        limit = time.monotonic() + 100
        while not over.wait(0.02):
            for worker in workers:
                try:
                    note = json.loads(Path(worker.temporary, "running", "solve.json").read_text("utf-8").partition("\n")[0])
                except (OSError, ValueError):
                    continue
                if ready(note):
                    time.sleep(0.2)
                    worker.proc.kill() if os.name == "nt" else worker.proc.send_signal(signal.SIGSEGV)
                    return
            if time.monotonic() > limit:
                errors.append("no such solve")
                for worker in workers:
                    worker.proc.kill()
                return

    _native_client.close()
    thread = threading.Thread(target=end)
    with patch.object(_native_client, "Worker", Worker):
        thread.start()
        try:
            yield
        finally:
            over.set()
            thread.join()
    assert not errors, errors


def balance(note):
    return note["model"] == "Balance"


@unittest.skipUnless(_backend.installed(), "needs the Rust engine")
class CrashTests(unittest.TestCase):
    def setUp(self):
        mode = patch.dict(os.environ, OPENGAMS_BACKEND="rust")
        mode.start()
        self.addCleanup(mode.stop)
        self.addCleanup(_native_client.close)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.reason = "exit code 0x1" if os.name == "nt" else "signal 11, SIGSEGV"

    def run_cli(self, source, *options, ready=balance):
        (self.folder / "main.gms").write_text(source, encoding="utf-8")
        with (
            crash(ready),
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            code = cli.main(["run", str(self.folder / "main.gms"), *options])
        return code, out.getvalue(), err.getvalue()

    def read(self, name):
        return (self.folder / name).read_text(encoding="utf-8")

    def test_the_finished_work_stays(self):
        for options in ((), ("--ogdx", str(self.folder / "all.gdx"))):
            with self.subTest(options=options):
                code, out, err = self.run_cli(
                    FIRST + "execute_unload 'before.gdx', a;" + LONG.format(before="", after="display 'never';"),
                    "--lst", str(self.folder / "main.lst"), *options,
                )
                self.assertEqual(code, 2)
                self.assertIn(f"crashed in solve 2: MIP model Balance, line 9 of main.gms ({self.reason})", err)
                self.assertIn("Try 'option mip = bnb;' before the solve, or set OPENGAMS_BACKEND=python", err)
                self.assertIn(f"open are written up to here: {self.folder.resolve() / 'open.txt'}", err)
                for listing in (out, self.read("main.lst")):
                    self.assertIn("PARAMETER a", listing)
                    self.assertIn("MODEL   first", listing)
                    self.assertNotIn("never", listing)
                self.assertIn("**** The Rust engine crashed", self.read("main.lst"))
                self.assertEqual(self.read("closed.txt").strip(), "closed")
                self.assertEqual(self.read("open.txt").splitlines(), ["first row", "y    3.000"])
                self.assertEqual(run_gams("$gdxin before.gdx\nscalar a;\n$load a", base_dir=self.folder).params["a"].get(()), 3)
                self.assertFalse(list(self.folder.glob("*.tmp")) + list(self.folder.glob("all*")))

    def test_the_next_program_runs(self):
        with self.assertRaisesRegex(OpenGAMSError, "crashed in solve 1: MIP model Balance"), crash():
            run_gams(LONG.format(before="", after=""))
        self.assertEqual(run_gams("scalar a; a = 2;").params["a"].get(()), 2)

    def test_studio_shows_the_message(self):
        with crash():
            code, answer = handle_run_request({"source": LONG.format(before="", after="")})
        self.assertEqual(code, 400)
        self.assertIn("crashed in solve 1: MIP model Balance, line 6", answer["error"])

    def test_a_solve_in_the_background(self):
        """The program goes on. What it closes meanwhile must not be replaced by the text of an earlier solve."""
        later = """scalar h; h = Balance.handle; put f 'later' /; putclose f; file k /k.txt/; put k 'k' /;
        first.solvelink = 0; solve first using lp min w; h = sleep(100);"""
        code, _, err = self.run_cli(
            FIRST + LONG.format(before="Balance.solveLink = 3;", after=later), "--quiet",
            ready=lambda note: note["model"] == "first" and note["background"],
        )
        self.assertEqual(code, 2)
        self.assertIn(f"crashed while it solved in the background ({self.reason}). The last to start was solve", err)
        self.assertEqual(self.read("open.txt").splitlines(), ["first row", "y    3.000", "later"])
        self.assertEqual(self.read("k.txt").splitlines(), ["k"])


class StopTests(unittest.TestCase):
    def test_the_end_waits_for_a_file_and_allows_no_other(self):
        with tempfile.TemporaryDirectory() as folder:
            writing = Path(folder, "writing")
            writing.touch()
            timer = threading.Timer(0.2, writing.unlink)
            timer.start()
            start = time.monotonic()
            _native_client.no_more_files(folder)
            timer.join()
            self.assertGreaterEqual(time.monotonic() - start, 0.15)
            self.assertTrue(Path(folder, "stop").exists())
            writing.touch()
            _native_client.no_more_files(folder, seconds=0.1)  # a drive that does not answer


if __name__ == "__main__":
    sys.exit(unittest.main())
