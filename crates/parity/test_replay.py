import gzip
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from capture import inputs
from reference import observe
from run import (
    before_solve,
    cache_suffix,
    classify,
    diff,
    metrics,
    private_reference,
    public,
    public_baseline,
    reference,
    reference_worker,
    report,
    summary_row,
)


class CompareTests(unittest.TestCase):
    def test_capture_preserves_mixed_override_keys_for_both_engines(self):
        source = (
            "set i /'a.1',b/, j /x,y/; parameter p(i,j); scalar t; t=sum((i,j),p(i,j));"
        )
        with TemporaryDirectory() as folder:
            runtime = SimpleNamespace(
                base_dir=folder,
                forced_solver=None,
                check_only=False,
                allow_file_io=False,
                allow_exec=False,
                gams_args=None,
                filename=None,
                max_passes=float("inf"),
                param_overrides={"p": {"a.1.x": 100, ("b", "y"): 200}},
            )
            job = json.loads(inputs(runtime, source))
        self.assertEqual(
            job["options"]["param_overrides"]["p"], [["a.1.x", 100], [["b", "y"], 200]]
        )
        expected, _ = observe(job)
        self.assertEqual(expected["state"]["params"]["t"]["records"], [[[], 300.0]])

    def test_public_recheck_is_paired_by_job_and_never_duplicated(self):
        a = {"key": "a", "status": "equal"}
        b = {"key": "b", "status": "different"}
        c = {"key": "c", "status": "unsupported"}
        self.assertEqual(public_baseline([a, b, c], [c, a]), [c, a])
        self.assertEqual(public_baseline([], [a]), [])
        for full, sample in [([a], []), ([a], [b]), ([b, b], [b]), ([c], [c, c])]:
            with self.assertRaises(ValueError):
                public_baseline(full, sample)

    def test_public_selection_precedes_unpacking_and_reading(self):
        repos = [("a/one", "111", ""), ("b/two", "222", "")]
        with TemporaryDirectory() as tmp, patch("run.corpus.CORPUS", repos):
            root = Path(tmp)
            path = root / "public" / "selected"
            path.mkdir(parents=True)
            file = path / "in.gms"
            file.write_text("scalar n /1/;")
            with (
                patch("run.corpus.slug", return_value="selected") as slug,
                patch("run.corpus.main_files", return_value=([file], [])),
                patch("run.corpus.unpack") as unpack,
            ):
                entries = list(public(root, root, {"b/two"}))
                self.assertEqual([e[0] for e in entries], ["b/two/in.gms"])
                for names in [set(), {"a/unlisted"}]:
                    with self.assertRaises(ValueError):
                        list(public(root, root, names))
                slug.assert_called_once_with("b/two", "222")
                unpack.assert_not_called()

    def test_public_recheck_keeps_both_rows_and_counts_fallback_once(self):
        gap = {
            "key": "a",
            "name": "a/one",
            "user": "unsupported",
            "status": "unsupported",
        }
        old = {"key": "b", "name": "b/two", "user": "different", "status": "different"}
        new = dict(old, user="equal", status="equal")
        with TemporaryDirectory() as tmp, patch("run.ROOT", Path(tmp)):
            root = Path(tmp)
            (root / "crates").mkdir()
            verdicts = "\n## Remaining differences\n\nWritten by hand.\n"
            (root / "crates/PARITY.md").write_text("old counts\n" + verdicts)
            for name, entries in [
                ("public", [gap, old]),
                ("public-recheck", [new, gap]),
            ]:
                (root / (name + ".jsonl")).write_text(
                    "\n".join(map(json.dumps, entries))
                )
            report(root)
            text = (root / "crates/PARITY.md").read_text()
            self.assertIn("| public | 2 | 0 | 1 | 1 | 0 |", text)
            self.assertIn("| public recheck | 2 | 1 | 0 | 1 | 1 |", text)
            self.assertIn("1 (public 1)", text)
            self.assertIn("same 2 inputs", text)
            self.assertNotIn("old counts", text)
            self.assertTrue(text.endswith("\n" + verdicts))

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

    def test_trusted_host_cache_separates_measured_process_and_scratch_inputs(self):
        a, b = Path("/a"), Path("/b")
        command = {"source": "execute.async 'example';"}
        self.assertEqual(cache_suffix(command, True, a), ".pids.trusted.gz")
        self.assertEqual(cache_suffix(command, False, a), ".gz")
        job = {"source": "file f / '%GAMS.SCRDIR%name' /;"}
        self.assertNotEqual(cache_suffix(job, True, a), cache_suffix(job, True, b))
        self.assertEqual(cache_suffix(job, False, a), ".gz")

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
            # Python 0.7.3 does not say that GAMS stops at a new label.
            self.assertIn("added labels", actual["state"]["log"].pop())
            self.assertEqual(diff(expected, actual), None)
            self.assertEqual(actual["state"]["labels"], ["Late", "Later"])
