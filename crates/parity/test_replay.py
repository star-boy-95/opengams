import gzip
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from reference import observe
from run import (
    before_solve,
    classify,
    diff,
    metrics,
    private_reference,
    reference,
    reference_worker,
    summary_row,
)


class CompareTests(unittest.TestCase):
    def test_pending_capture_is_unmeasured_without_a_cached_failure(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        with TemporaryDirectory() as name:
            work = Path(name)
            args = SimpleNamespace(
                work=work, trust_fixtures=False, refresh=False, skip_uncaptured=True
            )
            with patch(
                "run.attempt", side_effect=AssertionError("attempted a pending job")
            ):
                ref, elapsed = reference({"source": "scalar x;"}, "pending", args, None)
            self.assertEqual(elapsed, 0)
            self.assertFalse(list((work / "oracle").glob("*.gz")))
            row = {"status": classify(ref, {})[0]}
            metrics(ref, {}, row, work)
            self.assertEqual(row["status"], "unsupported")
            self.assertEqual(row["user"], "unsupported")
            self.assertIsNone(row["claims"])
            self.assertIsNone(row["before_difference"])

    def test_external_archive_clock_and_scratch_are_scoped(self):
        import zipfile

        from controlled import SCRATCH, host_io, scratch

        from opengams.lang.preprocessor import scratch_dir

        original = zipfile.time
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with scratch(root), host_io(root):
                self.assertEqual(Path(scratch_dir()), root / SCRATCH)
                with zipfile.ZipFile(root / "test.xlsx", "w") as archive:
                    archive.writestr("a", b"constant")
                    archive.writestr(
                        zipfile.ZipInfo("b", (2010, 1, 1, 0, 0, 0)), b"explicit"
                    )
                with zipfile.ZipFile(root / "test.xlsx") as archive:
                    self.assertEqual(
                        archive.getinfo("a").date_time, (2000, 1, 1, 0, 0, 0)
                    )
                    self.assertEqual(
                        archive.getinfo("b").date_time, (2010, 1, 1, 0, 0, 0)
                    )
                with self.assertRaises(FileExistsError), scratch(root):
                    self.fail("overwriting a fixture directory")
            self.assertFalse((root / SCRATCH).exists())
            self.assertIs(zipfile.time, original)

    def test_snapshot_coverage_does_not_inflate_results(self):
        rows = [
            {"status": "equal", "before_difference": ""},
            {"status": "unsupported", "before_difference": ""},
            {"status": "different", "before_difference": ".state"},
            {"status": "unsupported"},
        ]
        self.assertEqual(
            summary_row("sample", rows), ["sample", 4, 1, 1, 2, "—", "—", "—", "2/3"]
        )

    def test_strict_before_solve(self):
        ref = {"before": {"x": 1.0}, "solves": [{"objective": 1.0}]}
        self.assertEqual(
            classify(ref, dict(ref, solves=[{"objective": 1.0000001}]))[0], "equal"
        )
        self.assertEqual(
            classify(ref, dict(ref, before={"x": 1.0000000000000002}))[0], "different"
        )
        self.assertTrue(diff(0.0, -0.0))
        self.assertTrue(diff("EPS", 0.0))
        self.assertTrue(diff(["a", "b"], ["b", "a"]))

    def test_partial_run_keeps_full_gap(self):
        ref = {"before": {"x": 2.0}, "solves": [{}]}
        out = {"before": {"x": 2.0}, "unsupported": {"line": 2, "message": "solver"}}
        self.assertEqual(before_solve(ref, out), "")
        self.assertEqual(classify(ref, out)[0], "unsupported")
        self.assertIsNone(before_solve(ref, {}))
        out["before"]["x"] = 2.000000000000001
        self.assertIn(".before.x", before_solve(ref, out))

    def test_error_kinds_and_lines(self):
        ref = {"error": {"kind": "LexError", "line": 2, "message": "a"}}
        self.assertEqual(
            classify(ref, {"error": dict(ref["error"], line=1)})[0], "different"
        )
        self.assertEqual(classify(ref, {"unsupported": ref["error"]})[0], "unsupported")
        self.assertEqual(classify(ref, {"failure": "panic"})[0], "different")
        self.assertEqual(classify(ref, ref)[0], "equal")

    def test_measured_inputs_are_actual_reads_in_evaluation_order(self):
        out, _ = observe(
            {"source": "scalar a,b,c; a=timeElapsed; b=timeExec; c$0=timeElapsed;"}
        )
        self.assertEqual(
            [x[0] for x in out["system_inputs"]], ["timeelapsed", "timeexec"]
        )
        self.assertEqual(
            out["system_inputs"][0][1], out["state"]["params"]["a"]["records"][0][1]
        )

    def test_record_solve_times_without_model_values(self):
        out, _ = observe(
            {
                "source": "variable x; equation e; e..x=e=0; model m/all/; solve m using cns; scalar a; a=m.resgen; m.resgen=7;",
                "options": {"check_only": True},
            }
        )
        [(generation, solver)] = out["solve_times"]
        self.assertGreater(generation, 0)
        self.assertEqual(solver, 0)
        self.assertEqual(out["state"]["params"]["a"]["records"][0][1], generation)

    def test_reference_worker(self):
        data = {"source": "scalar x /2/; x=3;"}
        self.assertEqual(reference_worker(data, 10)[0], observe(data)[0])
        self.assertIn("failure", reference_worker(data, 0.0001)[0])

    def test_snapshot_is_not_mutated(self):
        out, _ = observe(
            {
                "source": "scalar p /eps/; variable x; equation e; e..x=e=0;"
                "model m/all/; solve m using cns; p=4;",
                "options": {"check_only": True},
            }
        )
        self.assertEqual(out["before"]["params"]["p"]["records"][0][1], "EPS")
        self.assertEqual(out["state"]["params"]["p"]["records"][0][1], 4)
        self.assertEqual(out["solves"][0]["model_status"], 14)

    def test_private_replay_needs_the_reference_for_any_verdict(self):
        with TemporaryDirectory() as tmp:
            inputs = Path(tmp, "inputs")
            expected = {"solves": [], "state": {"example": "x" * 100}}
            with gzip.open(inputs.parent / "expected.gz", "wt") as f:
                json.dump([expected, 1.234], f)
            for gap in ({"unsupported": {}}, {"failure": "timeout"}):
                self.assertEqual(private_reference(inputs, gap), ({}, 1.234))
            obs, seconds = private_reference(inputs, {})
            self.assertEqual(obs, expected)
            self.assertEqual(seconds, 1.234)


class TrustedReplayTests(unittest.TestCase):
    def test_large_observation_can_release_the_worker_before_decoding(self):
        from types import SimpleNamespace

        from reference import ROOT
        from run import Runner

        worker = Runner(release_on_reply=True)
        with TemporaryDirectory() as work:
            args = SimpleNamespace(
                work=Path(work), timeout=15, bin=ROOT / "target/debug/ogrun"
            )
            data = {"source": "scalar x /2/;", "options": {"io_root": work}}
            for _ in range(2):
                out, _ = worker.run(args, data)
                self.assertIn("state", out)
                self.assertIsNone(worker.proc)

    def test_explicit_opt_in(self):
        from types import SimpleNamespace

        from reference import ROOT
        from run import replay

        job = {
            "options": {"allow_exec": True},
            "source": """Set i /A,b/; Parameter p(i);
$onEmbeddedCode Python:
values = [(k, 2) for k in gams.get("i")]
$offEmbeddedCode
$onEmbeddedCode Python:
gams.set("p",values)
$offEmbeddedCode p
display p;
""",
        }
        with TemporaryDirectory() as work:
            args = SimpleNamespace(
                work=Path(work),
                timeout=15,
                bin=ROOT / "target/debug/ogrun",
                trust_fixtures=False,
            )
            self.assertIn("failure", replay(job, "python", args)[0])
            self.assertIn("unsupported", replay(job, "rust", args)[0])
            args.trust_fixtures = True
            expected, _ = replay(job, "python", args)
            actual, _ = replay(job, "rust", args)
            self.assertIn("state", expected)
            self.assertEqual(diff(expected, actual), None)
            self.assertEqual(
                actual["state"]["params"]["p"]["records"], [[["a"], 2], [["b"], 2]]
            )

    def test_commands_and_echo(self):
        from types import SimpleNamespace

        from reference import ROOT
        from run import replay

        job = {
            "options": {"allow_exec": True},
            "source": """$call 'exit 1'
$if errorlevel 1 $set n 42
$onecho > inc.gms
scalar r /%n%/;
$offecho
$include inc
execute 'exit 2';
r = r + errorlevel;
File f / results.txt /; put f;
$onputS
text %n%

$offput
putclose r:0:0;
""",
        }
        with TemporaryDirectory() as work:
            args = SimpleNamespace(
                work=Path(work),
                timeout=15,
                bin=ROOT / "target/debug/ogrun",
                trust_fixtures=True,
            )
            expected, _ = replay(job, "python", args)
            actual, _ = replay(job, "rust", args)
            self.assertEqual(diff(expected, actual), None)
            self.assertEqual(actual["state"]["params"]["r"]["records"], [[[], 44]])

    def test_namespace_pause_and_labels(self):
        from types import SimpleNamespace

        from reference import ROOT
        from run import replay

        job = {
            "options": {"allow_exec": True},
            "source": """Set i(*); Parameter p(i);
$onEmbeddedCode Python:
values=["Late","Later"]
$offEmbeddedCode
embeddedCode Python:
gams.set("i",values)
pauseEmbeddedCode i;
continueEmbeddedCode:
gams.set("p",[(k,3) for k in gams.get("i")])
endEmbeddedCode p;
display p;
""",
        }
        with TemporaryDirectory() as work:
            args = SimpleNamespace(
                work=Path(work),
                timeout=15,
                bin=ROOT / "target/debug/ogrun",
                trust_fixtures=True,
            )
            expected, _ = replay(job, "python", args)
            actual, _ = replay(job, "rust", args)
            self.assertEqual(diff(expected, actual), None)
            self.assertEqual(actual["state"]["labels"], ["Late", "Later"])
