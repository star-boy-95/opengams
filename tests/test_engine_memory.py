"""Programs with many solves: what stays in memory, and what the caller still gets."""

import contextlib
import copy
import io
import json
import os
import pickle
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from opengams import _backend, _native_client, _native_results, cli, run_gams
from opengams.errors import OpenGAMSError
from opengams.lang.runtime import GAMSRuntime
from opengams.reporting.listing import context_to_dict, generate_listing

# In each year a display of 3,000 numbers and a small solve
YEARS = """set i /1*3000/, t /1*{solves}/; parameter c(i); c(i) = uniform(0, 1); variable z; scalar k; equation e; e.. z =g= k;
model m /e/; loop(t, k = ord(t); solve m using lp min z; display c;);
"""
LOOP = """$title Größe
set i /1*300/, t /1*{solves}/; parameter c(i); c(i) = ord(i); positive variable x(i); variable z; scalar k;
equations o, e(i); o.. z =e= sum(i, c(i)*x(i)); e(i).. x(i) + x(i-1) =g= 1 + k/ord(i); model m /all/;
loop(t, k = ord(t); solve m using lp min z; display k, 'text'; if(mod(ord(t), 7) = 0, display x.l););
{end}
"""
# Peak memory in MB of the engine and of the caller, after a small program and after a long one
MEASURE = """
import resource, sys
from opengams import _native_client, cli, run_gams
def peak():
    _native_client.close()
    unit = 1 << (20 if sys.platform == "darwin" else 10)
    return [resource.getrusage(who).ru_maxrss / unit for who in (resource.RUSAGE_CHILDREN, resource.RUSAGE_SELF)]
peaks = []
for solves in (20, 320):
    if sys.argv[1] == "api":
        assert len(run_gams(open(f"{solves}.gms", encoding="utf-8").read()).solves) == solves
    else:
        assert cli.main(["run", f"{solves}.gms", "--quiet", *sys.argv[2:]]) == 0
    peaks.append(peak())
print(*(after - before for before, after in zip(*peaks)))
"""


def program(solves, end=""):
    return LOOP.format(solves=solves, end=end)


def without_times(listing):
    return re.sub(r"(RESOURCE USAGE, LIMIT) +[\d.]+", r"\1", listing).rstrip("\n")


@unittest.skipUnless(_backend.installed(), "needs the Rust engine")
class MemoryTests(unittest.TestCase):
    def setUp(self):
        mode = patch.dict(os.environ, OPENGAMS_BACKEND="rust")
        mode.start()
        self.addCleanup(mode.stop)
        self.addCleanup(_native_client.close)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    @unittest.skipIf(os.name == "nt", "Windows has no such measurement")
    def test_memory_does_not_grow_with_the_solves(self):
        """300 more solves have 17 MB of listing, which took 45 MB in each process when it was kept, and the records 250 MB."""
        for solves in (20, 320):
            (self.folder / f"{solves}.gms").write_text(program(solves), encoding="utf-8")
        self.check_growth(("lst", 15), ("ogdx", 15), ("api", 60))

    @unittest.skipIf(os.name == "nt", "Windows has no such measurement")
    def test_memory_does_not_grow_with_the_displays(self):
        """300 more displays took 165 to 350 MB in the engine, also if nobody wanted to see them."""
        for solves in (20, 320):
            (self.folder / f"{solves}.gms").write_text(YEARS.format(solves=solves), encoding="utf-8")
        self.check_growth(("quiet", 15), ("lst", 15), ("ogdx", 40))

    def check_growth(self, *ways):
        for way, caller in ways:
            with self.subTest(way=way):
                options = {"lst": ["--lst", "x.lst"], "ogdx": ["--ogdx", "x.gdx", "--lst", "y.lst"]}.get(way, [])
                done = subprocess.run(
                    [sys.executable, "-c", MEASURE, way, *options], cwd=self.folder, capture_output=True, text=True,
                    env=os.environ | {"PYTHONPATH": os.pathsep.join(map(os.path.abspath, filter(None, sys.path)))},
                )
                self.assertEqual(done.returncode, 0, done.stderr)
                grown = list(map(float, done.stdout.split()))
                self.assertLess(grown[0], 25, "MB more in the engine")
                self.assertLess(grown[1], caller, "MB more in the caller")

    def test_a_long_listing_is_complete(self):
        """Its first parts are in files. It must be the one that Python writes from the symbols."""
        for end, code in (("display c;", 0), ("abort 'stop', k;", 2)):
            with self.subTest(end=end):
                (self.folder / "main.gms").write_text(program(60, end), encoding="utf-8")
                rt = GAMSRuntime(filename="main.gms")
                error = ""
                try:
                    rt.run_source(program(60, end))
                except OpenGAMSError as exc:
                    error = f"**** {exc}\n"
                expected = generate_listing(rt.ctx) + error
                self.assertGreater(len(expected), 3_000_000)
                for options in ((), ("--ogdx", str(self.folder / "x.gdx"))):
                    with (
                        contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err,
                    ):
                        self.assertEqual(
                            cli.main(["run", str(self.folder / "main.gms"), "--lst", str(self.folder / "x.lst"), *options]), code)
                    listing = (self.folder / "x.lst").read_text(encoding="utf-8")
                    self.assertEqual(without_times(listing), without_times(expected))
                    self.assertEqual(out.getvalue(), listing.removesuffix(error) + "\n" * (not error))
                    self.assertEqual("Aborted: stop (k)" in err.getvalue(), bool(error))

    def test_a_full_disk_does_not_lose_a_listing(self):
        """The copy that outlives the engine then stays in memory."""
        (self.folder / "solves").write_bytes("aßb".encode())
        parts = [{"file": "solves", "size": 3}, "c", {"file": "displays", "size": 0}, "d\n"]
        for temporary in (tempfile.TemporaryFile, OSError):
            with patch.object(_native_client.tempfile, "TemporaryFile", side_effect=temporary):
                listing = _native_client.Listing(parts, self.folder)
            self.assertEqual("".join(listing), "aßcd\n")
            self.assertEqual("".join(listing.removesuffix("d\n")), "aßc")
            listing.file.close()

    def test_a_problem_is_built_when_it_is_needed(self):
        ctx = run_gams(program(3))
        first, last = ctx.solves[0], ctx.solves[-1]
        self.assertIs(last.problem, ctx.models["m"].last_problem)
        self.assertEqual(len(context_to_dict(ctx)["solves"][0]["variables"]), 301)
        self.assertNotIn("problem", vars(first))
        copies = [copy.deepcopy(first), pickle.loads(pickle.dumps(first))]
        problem = first.problem
        self.assertIs(problem, first.problem)
        problem.variables[0].lower = -5  # a change stays
        self.assertEqual(first.look().variables[0].lower, -5)
        for other in copies:
            self.assertEqual(other.result, first.result)
            self.assertEqual([v.indices for v in other.problem.variables], [v.indices for v in problem.variables])
            self.assertNotEqual(other.problem.variables[0].lower, -5)
        with self.assertRaises(AttributeError):
            first.nothing

    def test_a_callback_sees_the_solves_before(self):
        from opengams.solvers.registry import solve_problem

        seen = []

        def solve(problem, solver):
            seen.append([record.result.objective_value for record in rt.ctx.solves])
            return solve_problem(problem)

        rt = GAMSRuntime(solve_callback=solve)
        ctx = rt.run_source(program(3))
        values = [record.result.objective_value for record in ctx.solves]
        self.assertEqual(seen, [values[:n] for n in range(3)])

    def test_a_host_can_take_the_records_without_the_messages(self):
        taken = []
        job = {"source": program(3), "options": {"output": "detailed"}}
        reply = json.loads(_backend.load().run(json.dumps(job), solved=taken.append))
        self.assertEqual([json.loads(record)["model"] for record in taken], ["m"] * 3)
        self.assertEqual(reply["solves"], [])
        self.assertIn("messages", reply)

    def test_the_message_if_memory_runs_out(self):
        """The records of all solves are part of the API, so this can happen."""
        store, stored = _native_results.store, []

        def full(line):
            if len(stored) == 2:
                raise MemoryError
            stored.append(line)
            return store(line)

        with patch.object(_native_results, "store", full), self.assertRaises(OpenGAMSError) as caught:
            run_gams(program(4))
        self.assertIn("Memory ran out after 2 solves. ctx.solves keeps the model", str(caught.exception))
        self.assertIn("GAMSRuntime(record_solve=function)", str(caught.exception))
        self.assertEqual(run_gams("scalar a; a = 2;").params["a"].get(()), 2)


if __name__ == "__main__":
    sys.exit(unittest.main())
