"""Phase attribution for profiler wrappers and instrumentation hooks."""

import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

from scripts import profile_run as profiler


class ProfileHookTests(unittest.TestCase):
    def test_nested_calls_restore_previous_phase(self):
        profile = profiler.Profile()

        def inner(fail):
            self.assertEqual(profile.phase, "verify")
            if fail:
                raise ValueError("inner failed")
            return "verified"

        verify = profile.wrap(inner, "verify")

        def outer(fail):
            self.assertEqual(profile.phase, "instantiate")
            try:
                return verify(fail)
            finally:
                self.assertEqual(profile.phase, "instantiate")

        instantiate = profile.wrap(outer, "instantiate")

        def run():
            self.assertEqual(instantiate(False), "verified")
            self.assertEqual(profile.phase, "other")
            with self.assertRaisesRegex(ValueError, "inner failed"):
                instantiate(True)
            self.assertEqual(profile.phase, "other")

        report, _ = profile.measure("nested", run)
        self.assertEqual(report["calls"]["instantiate"], 2)
        self.assertEqual(report["calls"]["verify"], 2)

    def test_worker_calls_leave_owner_phase_and_counts_untouched(self):
        profile = profiler.Profile()

        def worker():
            self.assertEqual(profile.phase, "instantiate")
            return "worker result"

        verify = profile.wrap(worker, "verify")

        def outer():
            with ThreadPoolExecutor(max_workers=1) as executor:
                self.assertEqual(executor.submit(verify).result(), "worker result")
            self.assertEqual(profile.phase, "instantiate")

        report, _ = profile.measure("threaded", profile.wrap(outer, "instantiate"))
        self.assertEqual(report["calls"]["instantiate"], 1)
        self.assertEqual(report["calls"]["verify"], 0)

    def test_regular_hooks_count_in_their_phases(self):
        rt = profiler.runtime.GAMSRuntime
        hooks = [
            ("preprocess", profiler.parser, "preprocess_gams"),
            ("parse", profiler.runtime, "parse_gams"),
            ("instantiate", rt, "instantiate_model"),
            ("solve", rt, "_run_solver"),
            ("gdx_io", rt, "_exec_gdx"),
            ("gdx_io", profiler.binary.GdxFile, "__init__"),
            ("gdx_io", profiler.binary.GdxFile, "load"),
            ("gdx_io", profiler.binary, "_write"),
            ("gdx_io", profiler.cli, "save_ogdx"),
            ("confirm_minimum", profiler.ipopt._Session, "confirm_minimum"),
            ("verify", profiler.provenance, "compute_max_residual"),
            ("verify", profiler.provenance, "row_violations"),
            ("reporting", profiler.runner, "_invoke_reports"),
            ("reporting", profiler.cli, "generate_listing"),
            ("reporting", profiler.cli, "context_to_dict"),
        ]
        verification = [
            (profiler.registry, ("check_constant_rows", "misjudged_rows", "verify_primal_feasibility")),
            (profiler.ipopt, ("solves_mcp", "verify_primal_feasibility")),
            (profiler.mcp, ("misjudged_rows", "solves_mcp")),
            (profiler.simplex, ("confirm", "verify_primal_feasibility")),
            (profiler.duality, ("confirm",)),
            (profiler.nlp, ("verify_primal_feasibility",)),
            (profiler.mip, ("verify_primal_feasibility",)),
            (profiler.minlp, ("verify_primal_feasibility",)),
            (profiler.scip, ("confirm", "misjudged_rows", "verify_primal_feasibility")),
            (profiler.clarabel, ("confirm", "misjudged_rows", "verify_primal_feasibility")),
        ]
        hooks.extend(("verify", module, name) for module, names in verification for name in names)
        try:
            from opengams.solvers.nlsystem import CompiledNLSystem
        except ModuleNotFoundError as exc:
            if exc.name != "numpy":
                raise
        else:
            hooks.append(("compile_tape", CompiledNLSystem, "__init__"))

        for phase, target, name in hooks:
            with self.subTest(target=target.__name__, hook=name), patch.object(
                target, name, return_value=SimpleNamespace(solver_name="stub")
            ) as original:
                report, result = profiler.Profile().measure(
                    name, lambda: getattr(target, name)()
                )
                original.assert_called_once_with()
                self.assertIs(result, original.return_value)
                self.assertEqual(
                    {key: value for key, value in report["calls"].items() if value},
                    {phase: 1},
                )
