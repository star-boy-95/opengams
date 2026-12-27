import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from subprocess import CalledProcessError
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import check_benchmark


class BenchmarkGateTests(unittest.TestCase):
    def test_paired_median_and_confirmation(self):
        cases = [
            ([1.2, 1.2, 10, 1.2, 1.2], 0),
            ([1.3] * 5 + [1.0] * 5, 0),
            ([1.25] * 10, 1),
        ]
        for ratios, expected in cases:
            with self.subTest(ratios=ratios), TemporaryDirectory() as directory:
                baseline, candidate = Path("baseline"), Path("candidate")
                candidate_times = iter([1.0, *ratios])
                with (
                    patch.object(check_benchmark, "profile") as profile,
                    redirect_stdout(io.StringIO()),
                ):
                    profile.side_effect = lambda tree, _: (
                        next(candidate_times) if tree == candidate else 1.0
                    )
                    self.assertEqual(check_benchmark.check(baseline, candidate, Path(directory)), expected)
                expected_order = [baseline, candidate]
                for pair in range(len(ratios)):
                    order = [baseline, candidate]
                    if (pair // 5 + pair % 5) % 2:
                        order.reverse()
                    expected_order.extend(order)
                self.assertEqual([call.args[0] for call in profile.call_args_list], expected_order)

    def test_invalid_timing_report(self):
        reports = [
            '{"cpu_seconds": true}', '{"cpu_seconds": NaN}', '{"cpu_seconds": 0}',
            '{"cpu_seconds": "1"}', '{}', '[]', 'invalid',
        ]
        with TemporaryDirectory() as directory:
            output = Path(directory) / "trial"
            for report in reports:
                with self.subTest(report=report), patch.object(check_benchmark.subprocess, "run") as run:
                    run.side_effect = lambda *args, **kwargs: output.with_suffix(".json").write_text(
                        report, encoding="utf-8"
                    )
                    with self.assertRaises(ValueError):
                        check_benchmark.profile(Path(directory), output)

    def test_wrong_checkout_and_solver_are_rejected(self):
        with TemporaryDirectory() as directory, patch.object(check_benchmark.subprocess, "run") as run:
            tree = Path(directory).resolve()
            output = tree / "trial"
            row = {"cpu_seconds": 1, "wall_seconds": 9, "opengams_path": str(tree / "opengams" / "__init__.py"),
                   "solvers": {"ipopt": 3}}
            run.side_effect = lambda *args, **kwargs: output.with_suffix(".json").write_text(
                json.dumps(row), encoding="utf-8"
            )
            self.assertEqual(check_benchmark.profile(tree, output), 1)
            with self.assertRaisesRegex(ValueError, "expected OpenGAMS"):
                check_benchmark.profile(tree / "empty", output)
            row["solvers"] = {"ipopt": 2, "auglag": 1}
            with self.assertRaisesRegex(ValueError, "three IPOPT"):
                check_benchmark.profile(tree, output)

    def test_failed_profile_is_not_retried(self):
        with TemporaryDirectory() as directory, patch.object(check_benchmark, "profile") as profile:
            profile.side_effect = CalledProcessError(2, "profile_run.py")
            with self.assertRaises(CalledProcessError):
                check_benchmark.check(Path("baseline"), Path("candidate"), Path(directory))
            profile.assert_called_once()
