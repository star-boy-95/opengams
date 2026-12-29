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
    private_reference,
    reference_worker,
    summary_row,
)


class CompareTests(unittest.TestCase):
    def test_snapshot_coverage_does_not_inflate_results(self):
        rows = [
            {"status": "equal", "before_difference": ""},
            {"status": "unsupported", "before_difference": ""},
            {"status": "different", "before_difference": ".state"},
            {"status": "unsupported"},
        ]
        self.assertEqual(summary_row("sample", rows), ["sample", 4, 1, 1, 2, "2/3"])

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
