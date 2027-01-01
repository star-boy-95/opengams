"""Comprehensive tests for opengams.manage.{trust,provenance,runner}.

Uses purely synthetic miniature multi-step CGE models (zero GTAP or proprietary files)
running on OpenGAMS's built-in pure-Python solvers (auglag + mcp) so every test runs
fast with zero third-party dependencies.
"""

from __future__ import annotations

import _thread
import atexit
import contextlib
import errno
import html
import importlib.util
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

from opengams import _backend
from opengams._version import __version__
from opengams.cli import main
from opengams.errors import EvaluationError, OpenGAMSError, SourceOrigin
from opengams.gdx.binary import GdxFile
from opengams.ir import ModelStatus, OptimizationProblem, SolveResult, SolveStatus
from opengams.lang import external
from opengams.manage.provenance import (
    PROVENANCE_FILENAME,
    load_provenance,
    sha256_file,
)
from opengams.manage.runner import (
    DEFAULT_SAM_CONSTR_VIOL_TOL,
    DEFAULT_SAM_TOL,
    STATE_FILENAME,
    ProgressEvent,
    RunnerError,
    run_project,
    run_sam_sensitivity,
)
from opengams.manage.trust import (
    TRUST_FILENAME,
    TrustError,
    TrustPrompt,
    check_trust,
    compute_manifest_sha256,
    ensure_trusted,
    is_trusted,
    load_trust_record,
    record_trust,
    revoke_trust,
    scan_exec_directives,
)
from opengams.manage.web import ManageWebApp
from opengams.manage.workers import FOLDER, Workers, _is_free, _programs, _remove, copy_scratch, hold_run
from opengams.solvers.ipopt import IPOPTSolver
from opengams.solvers.registry import solve_problem

RUST = _backend.select()[1] is not None  # the engine of run_gams and GAMSRuntime here


# ---------------------------------------------------------------------------
# Synthetic miniature multi-step CGE project (zero GTAP/kit files)
# ---------------------------------------------------------------------------

SYNTHETIC_INC = """\
* Shared sector definitions for synthetic multi-step CGE test model
Set i / stb, flt /;
"""

# Data step: strictly convex quadratic SAM balancing problem (`hpd`) with two sectors:
# - 'stb' has steep quadratic curvature (well-determined domestic share)
# - 'flt' has configurable curvature `flat_curv`: when tiny (1e-5), the balancing
#   valley is flat along `d_flt` + `e_flt` = 100 (mimicking export-dominated sectors
#   where small domestic-supply shifts inside a flat valley move baseline output).
SYNTHETIC_DATA_GMS = """\
$include fromGuiToRun.gms
$include sectors.inc
$if not set flatCurv $set flatCurv 1e-5
$if not set regName $set regName SYN

* Synthetic external call marker inside a guarded branch (never runs unless enabled)
$if set runMarker $call echo marker
$if set samFile $log Using custom SAM %samFile%

Scalar
    c_stb   / 2.0 /
    c_flt   / %flatCurv% /
    tot_stb / 100.0 /
    tot_flt / 100.0 /
    d0_stb  / 60.0 /
    d0_flt  / 5.0 /;

Positive Variables
    d_stb, e_stb, d_flt, e_flt;
Variable z;

d_stb.lo = 1.0;  d_stb.up = 99.0;  d_stb.l = 60.0;
e_stb.lo = 1.0;  e_stb.up = 99.0;  e_stb.l = 40.0;
d_flt.lo = 0.5;  d_flt.up = 99.0;  d_flt.l = 5.0;
e_flt.lo = 1.0;  e_flt.up = 99.5;  e_flt.l = 95.0;

Equations bal_stb, bal_flt, obj_hpd;
bal_stb.. d_stb + e_stb =e= tot_stb;
bal_flt.. d_flt + e_flt =e= tot_flt;
obj_hpd.. z =e= 0.01
              + c_stb * sqr(d_stb - d0_stb)
              + c_flt * sqr(d_flt - d0_flt);

Model hpd / bal_stb, bal_flt, obj_hpd /;
Solve hpd using qcp minimizing z;
abort$(hpd.modelstat > 2) "SAM balancing failed";

Parameters
    sam_dom(i)
    sam_exp(i)
    sam_obj;
sam_dom('stb') = d_stb.l;
sam_dom('flt') = d_flt.l;
sam_exp('stb') = e_stb.l;
sam_exp('flt') = e_flt.l;
sam_obj = z.l;

execute_unload 'reg/%regName%/sam_%regName%.gdx', sam_dom, sam_exp, sam_obj;
"""

# Baseline & Simulation CGE step:
# Reads balanced SAM from data step, checks %gams.optdir%, solves year-by-year CNS
# model from 2015..%lastSimYear%, supports optional infeasible auxiliary sub-model
# (m_ghgInv) that does NOT stop the run, and supports 'none' (shock=1.0) and
# 'numtest' (shock=1.1) exchange-rate homogeneity tests.
SYNTHETIC_RUN_GMS = """\
$include fromGuiToRun.gms
$include sectors.inc
$if not set RegGtapName $set RegGtapName SYN
$if not set lastSimYear $set lastSimYear 2018
$if not set shk_file $set shk_file none
$if not set includeAuxFail $set includeAuxFail 0

$setglobal seenOptDir %gams.optdir%

Set all_t / 2015*2020 /;
Set t(all_t);
t(all_t) = yes$(all_t.val <= %lastSimYear%);
Singleton Set t0(all_t) / 2015 /;
Set ts(all_t);

Parameters
    sam_dom(i)
    sam_exp(i)
    be(i) / stb 0.45, flt 0.55 /
    sh(i)
    ls(all_t)
    ks(all_t)
    ft(all_t)
    p0(i)
    shock_val / 1.0 /;

execute_load 'reg/%RegGtapName%/sam_%RegGtapName%.gdx', sam_dom, sam_exp;

* Demand share of 'flt' responds directly to its balanced domestic market share
Scalar dom_tot;
dom_tot = sam_dom('stb') + sam_dom('flt');
sh('stb') = sam_dom('stb') / dom_tot;
sh('flt') = sam_dom('flt') / dom_tot;

ls(all_t) = 100 * 1.02**(all_t.pos - 1);
ks(all_t) = 80 * 1.03**(all_t.pos - 1);
ft(all_t) = 5 * 1.01**(all_t.pos - 1);
p0(i) = 1.0;

$iftheni %shk_file%==numtest
  shock_val = 1.1;
$endif

* Optional infeasible auxiliary sub-model (models Ghana m_ghgInv behavior: non-fatal)
$ifthen %includeAuxFail%==1
  Positive Variable ghg_v;
  Variable ghg_obj;
  ghg_v.up = 1.0;
  ghg_v.l = 0.5;
  Equations e_ghg_bal, e_ghg_obj;
  e_ghg_bal.. ghg_v =e= 10.0;
  e_ghg_obj.. ghg_obj =e= sqr(ghg_v - 1.0);
  Model m_ghgInv / e_ghg_bal, e_ghg_obj /;
  Solve m_ghgInv using nlp minimizing ghg_obj;
$endif

Positive Variables
    p(i,all_t), xp(i,all_t), l(i,all_t), k(i,all_t), c(i,all_t), w(all_t), r(all_t);
Variables
    y(all_t), er(all_t), gdpmp(all_t), rgdpmp(all_t), walras(all_t);

Equations
    e_xp(i,all_t), e_l(i,all_t), e_k(i,all_t), e_c(i,all_t), e_y(all_t),
    e_ls(all_t), e_ks(all_t), e_p(all_t), e_flt(all_t), e_stb(all_t),
    e_gdp(all_t), e_rgdp(all_t);

e_xp(i,ts(all_t))..  xp(i,all_t) =e= l(i,all_t)**be(i) * k(i,all_t)**(1 - be(i));
e_l(i,ts(all_t))..   w(all_t)*l(i,all_t) =e= be(i)*p(i,all_t)*xp(i,all_t);
e_k(i,ts(all_t))..   r(all_t)*k(i,all_t) =e= (1 - be(i))*p(i,all_t)*xp(i,all_t);
e_c(i,ts(all_t))..   p(i,all_t)*c(i,all_t) =e= sh(i)*y(all_t);
e_y(ts(all_t))..     y(all_t) =e= w(all_t)*ls(all_t) + r(all_t)*ks(all_t) + er(all_t)*ft(all_t);
e_ls(ts(all_t))..    sum(i, l(i,all_t)) =e= ls(all_t);
e_ks(ts(all_t))..    sum(i, k(i,all_t)) =e= ks(all_t);
e_p(ts(all_t))..     p('stb',all_t) =e= er(all_t);
e_flt(ts(all_t))..   xp('flt',all_t) =e= c('flt',all_t);
e_stb(ts(all_t))..   xp('stb',all_t) + ft(all_t) =e= c('stb',all_t) + walras(all_t);
e_gdp(ts(all_t))..   gdpmp(all_t) =e= sum(i, p(i,all_t)*xp(i,all_t));
e_rgdp(ts(all_t))..  rgdpmp(all_t) =e= sum(i, p0(i)*xp(i,all_t));

Model cge / e_xp, e_l, e_k, e_c, e_y, e_ls, e_ks, e_p, e_flt, e_stb, e_gdp, e_rgdp /;

$iftheni %task%==Baseline
  p.l(i,all_t) = 1.0;
  xp.l(i,all_t) = 50.0;
  l.l(i,all_t) = 50.0;
  k.l(i,all_t) = 40.0;
  c.l(i,all_t) = 50.0;
  w.l(all_t) = 0.5;
  r.l(all_t) = 0.5;
  y.l(all_t) = 90.0;
  er.fx(all_t) = 1.0;
$else
  execute_load 'res/%RegGtapName%/%RegGtapName%_BaU.gdx', p, xp, l, k, c, w, r, y, er, gdpmp, rgdpmp, walras;
  option kill=xp.lo, kill=xp.up;
  er.fx(all_t) = er.l(t0) * shock_val;
$endif

p.lo(i,all_t) = 1e-6;
l.lo(i,all_t) = 1e-6;
k.lo(i,all_t) = 1e-6;
w.lo(all_t) = 1e-6;
r.lo(all_t) = 1e-6;

cge.holdfixed = 1;
loop(t,
  option kill=ts;
  ts(t) = yes;
  Solve cge using cns;
  abort$(cge.modelstat <> 16) "CGE year solve failed";
  xp.fx(i,t) = xp.l(i,t);
);
option kill=ts;

Parameter optdir_ok;
optdir_ok = 0;
$if exist "%gams.optdir%ipopt.opt" optdir_ok = 1;

$iftheni %task%==Baseline
  execute_unload 'res/%RegGtapName%/%RegGtapName%_BaU.gdx', p, xp, l, k, c, w, r, y, er, gdpmp, rgdpmp, walras, optdir_ok, sam_dom;
$else
  execute_unload 'res/%RegGtapName%/%shk_file%.gdx', p, xp, l, k, c, w, r, y, er, gdpmp, rgdpmp, walras, optdir_ok, sam_dom;
$endif
"""


def _build_synthetic_project(
    root: Path,
    *,
    pinned_commit: str = "4de012a",
    flat_curv: str = "1e-5",
    include_aux_fail: bool = False,
) -> Path:
    proj = root / "project"
    model_dir = proj / "model"
    (model_dir / "opt").mkdir(parents=True, exist_ok=True)
    (model_dir / "opt" / "ipopt.opt").write_text("tol 1e-11\n", encoding="utf-8")
    (model_dir / "sectors.inc").write_text(SYNTHETIC_INC, encoding="utf-8")
    (model_dir / "gtapSamV6.gms").write_text(
        SYNTHETIC_DATA_GMS.replace("%flatCurv%", flat_curv),
        encoding="utf-8",
    )
    (model_dir / "run.gms").write_text(
        SYNTHETIC_RUN_GMS.replace("%includeAuxFail%", "1" if include_aux_fail else "0"),
        encoding="utf-8",
    )

    manifest = compute_manifest_sha256(model_dir)
    project_meta = {
        "pinned_commit": pinned_commit,
        "manifest_sha256": manifest,
        "model_dir": "model",
        "runs_dir": "runs",
        "start_year": 2015,
        "last_year": 2020,
        "solver": "auto",
        "optdir": "opt",
        "sam_tol": DEFAULT_SAM_TOL,
        "sam_constr_viol_tol": DEFAULT_SAM_CONSTR_VIOL_TOL,
        "applied_patches": [],
    }
    (proj / "project.json").write_text(json.dumps(project_meta, indent=2) + "\n", encoding="utf-8")
    return proj


def _read_gdx_levels(path: Path, *names: str) -> dict[str, dict[tuple[str, ...], float]]:
    with GdxFile(path) as gdx:
        out: dict[str, dict[tuple[str, ...], float]] = {}
        for name in names:
            sym = gdx.load(name)
            out[name] = {
                k: float(rec[0]) if isinstance(rec, tuple) else float(rec)
                for k, rec in sym.records.items()
            }
        return out


# ---------------------------------------------------------------------------
# 1. Trust consent & hash-change invalidation tests
# ---------------------------------------------------------------------------


class TestTrustConsent(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.proj = _build_synthetic_project(self.root)
        self.model_dir = self.proj / "model"

    def test_non_interactive_refuses_without_consent_and_creates_no_files(self) -> None:
        with self.assertRaises(TrustError):
            ensure_trusted(
                self.proj,
                pinned_commit="4de012a",
                model_dir=self.model_dir,
                interactive=False,
            )
        self.assertFalse((self.proj / TRUST_FILENAME).exists())

    def test_refuses_without_a_usable_input(self) -> None:
        closed = io.StringIO()
        closed.close()
        for stdin in (None, closed):
            with mock.patch("sys.stdin", stdin), self.assertRaisesRegex(TrustError, "Non-interactive session"):
                ensure_trusted(self.proj, pinned_commit="4de012a", model_dir=self.model_dir)

    def test_callback_prompt_explains_exec_directives_and_remembers_once(self) -> None:
        prompts: list[TrustPrompt] = []

        def approve(prompt: TrustPrompt) -> bool:
            prompts.append(prompt)
            return True

        rec1 = ensure_trusted(
            self.proj,
            pinned_commit="4de012a",
            model_dir=self.model_dir,
            trust_callback=approve,
        )
        self.assertEqual(len(prompts), 1)
        self.assertEqual(prompts[0].pinned_commit, "4de012a")
        self.assertTrue(any("$call" in d for d in prompts[0].exec_directives))
        self.assertIn("4de012a", prompts[0].message)
        self.assertEqual(rec1.method, "callback")
        self.assertTrue(is_trusted(self.proj, pinned_commit="4de012a", manifest_sha256=rec1.manifest_sha256))

        # Second check MUST NOT prompt again
        rec2 = ensure_trusted(
            self.proj,
            pinned_commit="4de012a",
            model_dir=self.model_dir,
            trust_callback=approve,
        )
        self.assertEqual(len(prompts), 1)
        self.assertEqual(rec2.manifest_sha256, rec1.manifest_sha256)

    def test_gms_or_inc_change_automatically_revokes_consent_and_reprompts(self) -> None:
        # Grant initial trust
        rec = ensure_trusted(
            self.proj,
            pinned_commit="4de012a",
            model_dir=self.model_dir,
            trust_model=True,
        )
        self.assertEqual(rec.method, "flag")
        self.assertTrue((self.proj / TRUST_FILENAME).is_file())

        # Mutate a .gms file -> trust must automatically revoke!
        run_gms = self.model_dir / "run.gms"
        run_gms.write_text(run_gms.read_text(encoding="utf-8") + "\n* tampered\n", encoding="utf-8")

        status = check_trust(self.proj, pinned_commit="4de012a", model_dir=self.model_dir)
        self.assertFalse(status.trusted)
        self.assertTrue(status.revoked)
        self.assertNotEqual(status.manifest_sha256, rec.manifest_sha256)
        self.assertFalse((self.proj / TRUST_FILENAME).exists())

        # Re-approve via callback, then mutate an included .inc file -> also revokes!
        reprompted: list[TrustPrompt] = []
        ensure_trusted(
            self.proj,
            pinned_commit="4de012a",
            model_dir=self.model_dir,
            expected_manifest_sha256=rec.manifest_sha256,
            trust_callback=lambda p: (reprompted.append(p), True)[1],
        )
        self.assertEqual(len(reprompted), 1)
        self.assertTrue(reprompted[0].modified_since_setup)

        inc = self.model_dir / "sectors.inc"
        inc.write_text(inc.read_text(encoding="utf-8") + "\n* inc edit\n", encoding="utf-8")
        status_inc = check_trust(self.proj, pinned_commit="4de012a", model_dir=self.model_dir)
        self.assertFalse(status_inc.trusted)
        self.assertTrue(status_inc.revoked)

    def test_commit_change_automatically_revokes_consent(self) -> None:
        ensure_trusted(self.proj, pinned_commit="4de012a", model_dir=self.model_dir, trust_model=True)
        status = check_trust(self.proj, pinned_commit="deadbee", model_dir=self.model_dir)
        self.assertFalse(status.trusted)
        self.assertTrue(status.revoked)
        self.assertIsNone(load_trust_record(self.proj))

    def test_declining_callback_raises_and_writes_no_trust_file(self) -> None:
        with self.assertRaises(TrustError):
            ensure_trusted(
                self.proj,
                pinned_commit="4de012a",
                model_dir=self.model_dir,
                trust_callback=lambda _p: False,
            )
        self.assertFalse((self.proj / TRUST_FILENAME).exists())

    def test_symlink_in_model_dir_rejected(self) -> None:
        outside = self.root / "outside.gms"
        outside.write_text("* outside\n", encoding="utf-8")
        link = self.model_dir / "linked.gms"
        try:
            link.symlink_to(outside)
        except OSError:
            self.skipTest("symlinks unavailable on this platform")
        with self.assertRaises(TrustError):
            compute_manifest_sha256(self.model_dir)

    def test_scan_exec_directives_ignores_execute_load_and_comments(self) -> None:
        directives = scan_exec_directives(self.model_dir)
        self.assertTrue(any("$call echo marker" in d for d in directives))
        self.assertFalse(any("execute_load" in d or "execute_unload" in d for d in directives))

    def test_record_and_revoke_roundtrip(self) -> None:
        h = compute_manifest_sha256(self.model_dir)
        record_trust(self.proj, pinned_commit="4de012a", manifest_sha256=h, method="ui")
        self.assertTrue(is_trusted(self.proj, pinned_commit="4de012a", manifest_sha256=h))
        self.assertTrue(revoke_trust(self.proj))
        self.assertFalse(revoke_trust(self.proj))
        self.assertFalse(is_trusted(self.proj, pinned_commit="4de012a", manifest_sha256=h))

    def test_tty_prompt_approve_and_decline(self) -> None:
        with mock.patch("builtins.input", return_value="n"):
            with self.assertRaises(TrustError):
                ensure_trusted(
                    self.proj,
                    pinned_commit="4de012a",
                    model_dir=self.model_dir,
                    interactive=True,
                )
        self.assertFalse((self.proj / TRUST_FILENAME).exists())

        with mock.patch("builtins.input", return_value="y"):
            rec = ensure_trusted(
                self.proj,
                pinned_commit="4de012a",
                model_dir=self.model_dir,
                interactive=True,
            )
        self.assertEqual(rec.method, "tty")
        self.assertTrue(is_trusted(self.proj, pinned_commit="4de012a", manifest_sha256=rec.manifest_sha256))

    def test_corrupt_trust_file_fails_closed(self) -> None:
        (self.proj / TRUST_FILENAME).write_text("{not valid json", encoding="utf-8")
        self.assertIsNone(load_trust_record(self.proj))
        status = check_trust(self.proj, pinned_commit="4de012a", model_dir=self.model_dir)
        self.assertFalse(status.trusted)


# ---------------------------------------------------------------------------
# 2. Preflight zero-file-mutation & input validation tests
# ---------------------------------------------------------------------------


class TestPreflightAndSafety(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.proj = _build_synthetic_project(self.root)

    def test_preflight_failure_creates_zero_files(self) -> None:
        before = sorted(p.relative_to(self.proj).as_posix() for p in self.proj.rglob("*"))

        def failing_preflight(*, target_dir: Path) -> None:
            raise OpenGAMSError("Simulated missing IPOPT")

        with self.assertRaisesRegex(OpenGAMSError, "Simulated missing IPOPT"):
            run_project(
                self.proj,
                country="SYN",
                to_year=2017,
                scenarios=("none",),
                trust_model=True,
                preflight_fn=failing_preflight,
            )

        after = sorted(p.relative_to(self.proj).as_posix() for p in self.proj.rglob("*"))
        self.assertEqual(before, after)
        self.assertFalse((self.proj / "runs").exists())
        self.assertFalse((self.proj / TRUST_FILENAME).exists())

    def test_one_notice_for_each_program_that_changes_to_python(self) -> None:
        gap = {"unsupported": {"kind": "Unsupported", "message": "a gap", "line": 1}, "restart": True}
        with (
            mock.patch.dict(os.environ, OPENGAMS_BACKEND="auto"),
            mock.patch.object(_backend, "select", return_value=("auto", _backend)),
            mock.patch.object(_backend, "invoke", return_value=gap) as invoke,
            mock.patch("sys.stderr", new_callable=io.StringIO) as log,
        ):
            result = run_project(
                self.proj, country="SYN", to_year=2015, scenarios=(), trust_model=True, skip_preflight=True)
        self.assertEqual(result.status, "completed")
        notices = [line for line in log.getvalue().splitlines() if "using Python" in line]
        self.assertEqual(len(notices), invoke.call_count)
        self.assertEqual(invoke.call_count, len(result.steps))
        self.assertTrue(all(line.endswith("(a gap)") for line in notices), notices)

    @unittest.skipUnless(_backend.installed(), "needs the engine of opengams-fast")
    def test_rust_runs_every_step_and_check_without_the_python_engine(self) -> None:
        from opengams.lang.session import Runtime

        def run():
            shutil.rmtree(self.proj / "runs", ignore_errors=True)
            result = run_project(self.proj, country="SYN", to_year=2016, scenarios=("none",), trust_model=True,
                                 skip_preflight=True, sam_sensitivity=True, sensitivity_perturbations=1)
            self.assertEqual(result.status, "completed")
            return result, [(name, [(s["model_name"], s["model_status"]) for s in step.solves])
                            for name, step in result.steps.items()] + [result.sam_sensitivity.perturbations[0]["solved"]]

        expected = run()[1]
        stop = AssertionError("the Python engine")
        with (
            mock.patch.dict(os.environ, OPENGAMS_BACKEND="rust"),
            mock.patch.object(Runtime, "in_python", side_effect=stop),
            mock.patch("opengams.solvers.registry.SolverRegistry.solve", side_effect=stop),
        ):
            result, found = run()
        self.assertEqual(found, expected)

    def test_unsafe_country_or_scenario_rejected_before_creating_run_dir(self) -> None:
        for bad_country in ("../evil", "GHA\n$call rm", "GHA;bad", ".hidden"):
            with self.subTest(country=bad_country), self.assertRaises(RunnerError):
                run_project(
                    self.proj,
                    country=bad_country,
                    to_year=2017,
                    scenarios=("none",),
                    trust_model=True,
                    skip_preflight=True,
                )
        for bad_scen in ("../escape", "none\n$call x"):
            with self.subTest(scenario=bad_scen), self.assertRaises(RunnerError):
                run_project(
                    self.proj,
                    country="SYN",
                    to_year=2017,
                    scenarios=(bad_scen,),
                    trust_model=True,
                    skip_preflight=True,
                )
        bad_sam = self.root / "bad$sam;name.xlsx"
        bad_sam.write_text("dummy", encoding="utf-8")
        with self.assertRaises(RunnerError):
            run_project(
                self.proj,
                country="SYN",
                to_year=2017,
                scenarios=("none",),
                sam_path=bad_sam,
                trust_model=True,
                skip_preflight=True,
            )
        self.assertFalse((self.proj / "runs").exists())


# ---------------------------------------------------------------------------
# 3. Immutable runs, optdir, progress callbacks, auxiliary sub-models & reports
# ---------------------------------------------------------------------------


class TestImmutableRunsAndProgress(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.proj = _build_synthetic_project(self.root, include_aux_fail=True)

    def test_full_end_to_end_run_immutability_progress_and_homogeneity(self) -> None:
        model_dir = self.proj / "model"
        manifest_before = compute_manifest_sha256(model_dir)
        model_files_before = sorted(p.relative_to(model_dir).as_posix() for p in model_dir.rglob("*"))

        events: list[ProgressEvent] = []
        reports_calls: list[dict[str, Any]] = []

        def fake_reports(**kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
            reports_calls.append(kwargs)
            return {"overall_status": "WARN"}, {"summary_md": str(kwargs["run_dir"] / "summary.md")}

        res1 = run_project(
            self.proj,
            country="SYN",
            to_year=2017,
            scenarios=("none", "numtest"),
            trust_callback=lambda _p: True,
            progress_callback=events.append,
            skip_preflight=True,
            reports_fn=fake_reports,
        )

        # Base model/ directory MUST stay 100% clean and unchanged
        self.assertEqual(compute_manifest_sha256(model_dir), manifest_before)
        self.assertEqual(
            sorted(p.relative_to(model_dir).as_posix() for p in model_dir.rglob("*")),
            model_files_before,
        )
        self.assertFalse((model_dir / "fromGuiToRun.gms").exists())

        # Run result & immutable folder layout
        self.assertEqual(res1.status, "completed")
        self.assertRegex(res1.run_id, r"^\d{8}-\d{6}-SYN-[0-9a-f]{6}$")
        self.assertEqual(set(res1.steps), {"data", "baseline", "scenario:none", "scenario:numtest"})
        self.assertIsNotNone(res1.baseline_gdx)
        assert res1.baseline_gdx is not None
        self.assertTrue(res1.baseline_gdx.is_file())
        self.assertEqual(set(res1.scenario_gdxs), {"none", "numtest"})

        # Verify optdir=opt was propagated to GAMSRuntime
        bau = _read_gdx_levels(res1.baseline_gdx, "rgdpmp", "gdpmp", "er", "xp", "optdir_ok")
        self.assertEqual(bau["optdir_ok"][()], 1.0)

        # Verify economic homogeneity: none == baseline, numtest shifts nominal +10%, real unchanged
        none_data = _read_gdx_levels(res1.scenario_gdxs["none"], "rgdpmp", "gdpmp", "er", "xp")
        num_data = _read_gdx_levels(res1.scenario_gdxs["numtest"], "rgdpmp", "gdpmp", "er", "xp")
        for yr in ("2015", "2016", "2017"):
            self.assertAlmostEqual(none_data["gdpmp"][(yr,)], bau["gdpmp"][(yr,)], places=6)
            self.assertAlmostEqual(none_data["rgdpmp"][(yr,)], bau["rgdpmp"][(yr,)], places=6)
            self.assertAlmostEqual(num_data["gdpmp"][(yr,)] / bau["gdpmp"][(yr,)], 1.1, places=6)
            self.assertAlmostEqual(num_data["er"][(yr,)] / bau["er"][(yr,)], 1.1, places=6)
            self.assertAlmostEqual(num_data["rgdpmp"][(yr,)] / bau["rgdpmp"][(yr,)], 1.0, places=6)
            for sec in ("stb", "flt"):
                self.assertAlmostEqual(
                    num_data["xp"][(sec, yr)] / bau["xp"][(sec, yr)], 1.0, places=6
                )

        # Verify infeasible auxiliary sub-model (m_ghgInv) was recorded without aborting baseline
        bau_solves = res1.steps["baseline"].solves
        aux_solves = [s for s in bau_solves if s["model_name"] == "m_ghginv"]
        self.assertEqual(len(aux_solves), 1)
        self.assertTrue(aux_solves[0]["auxiliary"])
        self.assertFalse(aux_solves[0]["has_feasible_solution"])
        self.assertEqual(res1.steps["baseline"].year_solve_count, 3)

        # Verify step-by-step & year-by-year progress callbacks
        event_names = [e.event for e in events]
        self.assertEqual(event_names[0], "run_started")
        self.assertEqual(event_names[-1], "run_completed")
        self.assertIn("step_started", event_names)
        self.assertIn("step_completed", event_names)
        bau_years_emitted = [
            e.year for e in events if e.step == "baseline" and e.event == "solve_completed" and e.year
        ]
        self.assertEqual(bau_years_emitted, ["2015", "2016", "2017"])
        self.assertEqual(
            [e.message for e in events if e.step == "baseline" and e.model_name == "cge"],
            [
                "[baseline] Solving cge (year 2015)",
                "[baseline] Solved cge (2015): SOLVED",
                "[baseline] Solving cge (year 2016)",
                "[baseline] Solved cge (2016): SOLVED",
                "[baseline] Solving cge (year 2017)",
                "[baseline] Solved cge (2017): SOLVED",
            ],
        )

        # Verify reports hook was invoked with full contract
        self.assertEqual(len(reports_calls), 1)
        self.assertEqual(reports_calls[0]["run_dir"], res1.run_dir)
        self.assertEqual(reports_calls[0]["baseline_gdx"], res1.baseline_gdx)
        self.assertEqual(set(reports_calls[0]["scenario_gdxs"]), {"none", "numtest"})

        # Second run creates a brand-new immutable folder and does NOT touch res1
        res1_prov_before = (res1.run_dir / PROVENANCE_FILENAME).read_bytes()
        res2 = run_project(
            self.proj,
            country="SYN",
            to_year=2017,
            scenarios=("none",),
            skip_preflight=True,
        )
        self.assertNotEqual(res1.run_dir, res2.run_dir)
        self.assertNotEqual(res1.run_id, res2.run_id)
        self.assertEqual((res1.run_dir / PROVENANCE_FILENAME).read_bytes(), res1_prov_before)
        self.assertEqual(len(list((self.proj / "runs").iterdir())), 2)


# ---------------------------------------------------------------------------
# 4. Interruption & --resume checkpointing tests
# ---------------------------------------------------------------------------


def _return(value: str, on_event: Any) -> str:
    return value


def _make_folder(folder: Path, on_event: Any) -> None:
    """Show that it runs, then wait until the test lets it go."""
    folder.mkdir()
    while not (folder.parent / "go").exists():
        time.sleep(0.01)


def _leave_a_program(folder: Path, on_event: Any) -> None:
    code = "import os, sys, time\nfor _ in range(6000):\n    os.path.exists(sys.argv[1]) and sys.exit()\n    time.sleep(0.01)"
    subprocess.Popen([sys.executable, "-c", code, str(folder.parent / "end")], pass_fds=external.KEPT_OPEN)


def _end_after_the_result(how: str, on_event: Any) -> str:
    atexit.register(os._exit, 3) if how == "exit" else atexit.register(os.kill, os.getpid(), 9)
    return "result"


def _die_with_a_forked_child(project: Path, on_event: Any) -> None:
    if os.fork() == 0:
        os.setsid()  # so that nobody ends it together with the worker
        (project / "forked").touch()
        for _ in range(3000):
            if (project / "go").exists():
                os._exit(0)
            time.sleep(0.01)
        (project / "gave up").touch()
        os._exit(0)
    while not (project / "forked").exists():
        time.sleep(0.01)
    os.kill(os.getpid(), 9)


# What models call in these tests, on every system. It lies in the project folder.
MODEL_TOOL = """
import os, sys, time
from pathlib import Path

project = Path(__file__).parent

def wait_for(*names):
    deadline = time.monotonic() + 60
    while not any((project / name).exists() for name in names) and time.monotonic() < deadline:
        time.sleep(0.01)

verb, name = sys.argv[1:]
if verb == "touch":
    (project / name).touch()
elif verb == "wait":
    wait_for(name)
elif verb == "block" and not (project / "go").exists():  # says which processes run, then stays
    (project / (name + ".tmp")).write_text(f"{os.getppid()} {os.getpid()}")
    (project / (name + ".tmp")).replace(project / (name + ".pids"))
    wait_for("go")
"""


class TestParallelManage(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Many models do not quote the paths they build, so a space must not reach them.
        self.project = _build_synthetic_project(Path(tmp.name) / "my dir", flat_curv="1e-4")
        self.options = dict(country="SYN", to_year=2016, trust_model=True, skip_preflight=True)
        tool = self.project / "model_tool.py"
        tool.write_text(MODEL_TOOL)
        # "=" calls the program without a shell, so its parent is the worker.
        self.call = f'$call ="{Path(sys.executable).as_posix()}" "{tool.as_posix()}"'

    @contextlib.contextmanager
    def _workers(self) -> Iterator[Workers]:
        with hold_run(self.project), Workers(self.project, 1, print) as workers:
            yield workers

    def _append_run_code(self, code: str) -> None:
        with mock.patch(__name__ + ".SYNTHETIC_RUN_GMS", SYNTHETIC_RUN_GMS + code):
            _build_synthetic_project(self.project.parent, flat_curv="1e-4")

    def test_parallel_preserves_workspace_depth(self) -> None:
        self._append_run_code("""
$iftheni %task%==Simulation
$if not exist "../../workspace/sectors.inc" $abort missing baseline input
$if not exist "../%shk_file%/sectors.inc" $abort missing scenario directory
$if not exist "../../workspace_scenarios/%shk_file%/sectors.inc" $abort wrong workspace path
$endif
""")
        result = run_project(self.project, scenarios=("numtest", "extra"), jobs=2, **self.options)
        self.assertEqual(list(result.scenario_gdxs), ["numtest", "extra"])

    def test_sensitivity_preserves_workspace_depth(self) -> None:
        self._append_run_code("""
$iftheni %task%==Baseline
$ifthen not exist "../state.json"
$if not exist "../../../workspace/sectors.inc" $abort missing run workspace
$endif
$endif
""")
        options = dict(self.options, to_year=2015, scenarios=("numtest", "extra"),
                       sam_sensitivity=True, sensitivity_perturbations=2, sensitivity_epsilon=0.05)
        for jobs in (1, 2):
            with self.subTest(jobs=jobs):
                result = run_project(self.project, jobs=jobs, **options)
                draws = result.sam_sensitivity.to_dict()["perturbations"]
                self.assertEqual([d["error"] for d in draws], [None, None])
                self.assertTrue(all(d["solved"] for d in draws))

    def test_parallel_preserves_filesystem_error(self) -> None:
        def block_folder(event: ProgressEvent) -> None:
            if event.event == "step_completed" and event.step == "baseline":
                run_dir, = (p for p in (self.project / "runs").iterdir() if not (p / "workspace_scenarios").exists())
                (run_dir / "workspace_scenarios").touch()

        errors = []
        for jobs in (1, 2):
            with self.assertRaises(OSError) as caught:
                run_project(self.project, scenarios=("one", "two"), jobs=jobs, progress_callback=block_folder, **self.options)
            errors.append(caught.exception)
        self.assertIs(type(errors[0]), type(errors[1]))
        self.assertEqual((errors[0].errno, errors[0].strerror), (errors[1].errno, errors[1].strerror))
        self.assertIsNotNone(errors[1].errno)
        for error in errors:
            self.assertIn("workspace_scenarios", str(error.filename))

    def test_impossible_scenario_names_leave_no_run(self) -> None:
        for jobs in (1, 2):
            with self.assertRaisesRegex(RunnerError, "Scenario name 'a+' cannot be a file name here"):
                run_project(self.project, scenarios=("one", "a" * 250), jobs=jobs, **self.options)
        self.assertEqual(list((self.project / "runs").iterdir()), [])
        result = run_project(self.project, scenarios=("one", "scenario_one.gdx"), **dict(self.options, to_year=2015))
        self.assertEqual(list(result.scenario_gdxs), ["one", "scenario_one.gdx"])

    def _leave_system_files(self, folder: Path) -> None:
        for name in (".DS_Store", "._note.inc", "Thumbs.db", "desktop.ini"):
            path = folder / name
            if path.exists():
                path.chmod(0o600)
            path.write_bytes(b"\x00\x05\x16\x07" + str(time.monotonic_ns()).encode())
            path.chmod(0o444)  # as Windows does with desktop.ini

    def _interrupt_in_baseline(self, **options: Any) -> Path:
        def interrupt(event: ProgressEvent) -> None:
            if event.event == "step_started" and event.step == "baseline":
                raise KeyboardInterrupt

        prior = set((self.project / "runs").glob("*"))
        with self.assertRaises(KeyboardInterrupt):
            run_project(self.project, scenarios=("one",), progress_callback=interrupt, **options)
        run_dir, = set((self.project / "runs").iterdir()) - prior
        return run_dir

    def test_system_files_do_not_count_and_no_run_sees_them(self) -> None:
        from opengams.manage.provenance import collect_input_hashes
        from opengams.manage.web import _compute_manifest_sha256_fallback

        self._append_run_code("""
$if exist "._note.inc" $abort the model saw a file of the system
$if exist "Thumbs.db" $abort the model saw a file of the system
$if not exist "._draft.inc" $abort the model did not see a file of the user
""")
        model = self.project / "model"
        (model / "._draft.inc").write_text("* a name like those of macOS, but a file of the user\n")
        run_project(self.project, scenarios=(), **self.options)
        self._leave_system_files(model)
        options = dict(self.options, trust_model=False)  # the consent of the first run still holds
        run_dir = self._interrupt_in_baseline(**options)
        self._leave_system_files(model)
        self._leave_system_files(run_dir / "workspace")
        for _ in range(2):
            resumed = run_project(self.project, resume_dir=run_dir, **options)
            self.assertEqual(resumed.status, "completed")
        self.assertEqual([p.name for p in (run_dir / "workspace").iterdir() if p.name[0] in ".Td"], ["._draft.inc"])
        self.assertNotIn("error", json.loads((run_dir / STATE_FILENAME).read_text()))
        self.assertEqual(run_project(self.project, scenarios=(), **options).status, "completed")

        self.assertEqual(sorted(name for name in collect_input_hashes(self.project) if "/." in name or "/T" in name),
                         ["model/._draft.inc"])
        digest = compute_manifest_sha256(model)
        self.assertEqual(_compute_manifest_sha256_fallback(model), digest)
        (model / "._draft.inc").write_text("* changed\n")
        self.assertNotEqual(compute_manifest_sha256(model), digest)
        self.assertEqual(_compute_manifest_sha256_fallback(model), compute_manifest_sha256(model))

    def test_runs_and_consent_of_0_4_1_with_system_files_stay_valid(self) -> None:
        from opengams.manage.runner import _compute_workspace_manifest_sha256

        finished = run_project(self.project, scenarios=("one",), **self.options).run_dir
        interrupted = self._interrupt_in_baseline(**self.options)
        model = self.project / "model"
        for folder in (model, finished / "workspace", interrupted / "workspace"):
            self._leave_system_files(folder)
        # what 0.4.1 has recorded with these files in place
        manifest = compute_manifest_sha256(model, system_files=True)
        record_trust(self.project, pinned_commit="4de012a", manifest_sha256=manifest)
        options = dict(self.options, trust_model=False)
        for run_dir in (finished, interrupted):
            state = json.loads((run_dir / STATE_FILENAME).read_text())
            state["manifest_sha256"] = manifest
            state["workspace_manifest_sha256"] = _compute_workspace_manifest_sha256(run_dir, system_files=True)
            (run_dir / STATE_FILENAME).write_text(json.dumps(state))
            for _ in range(2):
                self.assertEqual(run_project(self.project, resume_dir=run_dir, **options).status, "completed")
        self._leave_system_files(model)  # the new digests were recorded, so that this does not count
        self.assertEqual(run_project(self.project, resume_dir=finished, **options).status, "completed")
        (model / "sectors.inc").write_text(SYNTHETIC_INC + "* changed\n")
        with self.assertRaises(TrustError):
            run_project(self.project, resume_dir=finished, trust_callback=lambda prompt: False, **options)

    def test_what_is_accepted_and_what_is_recorded_come_from_one_reading(self) -> None:
        """Files that change back while they are read are not accepted by one reading and recorded by another."""
        from opengams.manage.runner import _compute_workspace_manifest_sha256

        run_dir = self._interrupt_in_baseline(**self.options)
        model, state_file, read = self.project / "model", run_dir / STATE_FILENAME, Path.read_bytes
        self._leave_system_files(model)
        self._leave_system_files(run_dir / "workspace")
        old = compute_manifest_sha256(model, system_files=True)
        state = json.loads(state_file.read_text())
        state["manifest_sha256"] = old  # as 0.4.1 did
        state["workspace_manifest_sha256"] = _compute_workspace_manifest_sha256(run_dir, system_files=True)
        state_file.write_text(json.dumps(state))

        def resume(trust_model: bool = True) -> Any:
            return run_project(self.project, resume_dir=run_dir, **dict(self.options, trust_model=trust_model))

        def consent() -> None:
            record_trust(self.project, pinned_commit="4de012a", manifest_sha256=old)
            ensure_trusted(self.project, pinned_commit="4de012a", model_dir=model, trust_callback=lambda prompt: False)

        for folder, call, error in (
            (model, consent, "consent declined"),
            (model, resume, "model manifest changed since the run started"),
            (run_dir / "workspace", resume, "workspace files inside .* were modified"),
        ):
            file = folder / "sectors.inc"
            good = file.read_bytes()
            file.write_bytes(good + b"* changed\n")

            def then_change_back(path: Path) -> bytes:
                data = read(path)
                if path == file.resolve():
                    file.write_bytes(good)
                return data

            with self.subTest(error), mock.patch.object(Path, "read_bytes", then_change_back):
                with self.assertRaisesRegex(OpenGAMSError, error):
                    call()
            file.write_bytes(good)
        record_trust(self.project, pinned_commit="4de012a", manifest_sha256=old)
        for _ in range(2):
            self.assertEqual(resume(trust_model=False).status, "completed")
            self.assertEqual(json.loads(state_file.read_text())["manifest_sha256"], compute_manifest_sha256(model))

    @unittest.skipIf(os.name == "nt", "creating links needs special rights on Windows")
    def test_links_to_folders_above_and_a_run_by_two_names(self) -> None:
        root = self.project.resolve() / "root"
        (root / "scratch" / "sub").mkdir(parents=True)
        (root / "scratch" / "up").symlink_to("..")
        (root / "scratch" / "sub" / "top").symlink_to("..")
        copy = self.project.resolve() / "copy"
        copy_scratch(str(root / "scratch"), copy)
        self.assertEqual((copy / "up").resolve(), root)
        self.assertEqual((copy / "sub" / "top").resolve(), copy)
        # a link through a link follows when the link in between is changed
        for name in "ab":
            (root / "scratch" / name).mkdir()
            (root / "scratch" / name / "x").write_text(name)
        (root / "scratch" / "active").symlink_to("a")
        (root / "scratch" / "x").symlink_to("active/x")
        (root / "scratch" / "far").symlink_to(root / "scratch" / "active" / "x")
        copy_scratch(str(root / "scratch"), copy / "again")
        (copy / "again" / "active").unlink()
        (copy / "again" / "active").symlink_to("b")
        self.assertEqual([(copy / "again" / name).read_text() for name in ("x", "far")], ["b", "b"])
        (root / "scratch" / "sub" / "back").symlink_to("../../scratch/a/x")
        (root / "scratch" / "gone").symlink_to("../scratch/later")
        copy_scratch(str(root / "scratch"), root / "copies" / "0")
        self.assertEqual((root / "copies" / "0" / "sub" / "back").resolve(), root / "copies" / "0" / "a" / "x")
        self.assertEqual(os.path.realpath(root / "copies" / "0" / "gone"), str(root / "copies" / "0" / "later"))
        self.assertFalse(os.path.isabs(os.readlink(root / "copies" / "0" / "gone")))
        # a folder that cannot be written, and another name of the folder, as /var and /private/var on macOS
        (root / "alias").symlink_to("scratch")
        (root / "scratch" / "locked").mkdir()
        (root / "scratch" / "locked" / "outside").symlink_to("../../sibling")
        (root / "scratch" / "locked" / "alias").symlink_to(root / "alias" / "a" / "x")
        (root / "sibling").write_text("sibling")
        (root / "scratch" / "locked").chmod(0o555)
        for name in ("scratch", "alias"):
            with tempfile.TemporaryDirectory() as folder:
                copied = Path(folder).resolve() / "0"
                copy_scratch(str(root / name), copied)
                self.assertEqual((copied / "locked" / "outside").read_text(), "sibling")
                self.assertEqual((copied / "locked" / "alias").resolve(), copied / "a" / "x")
                self.assertEqual((copied / "locked").stat().st_mode & 0o777, 0o555)
        (root / "scratch" / "locked").chmod(0o755)
        (self.project / "same").symlink_to(root)
        with hold_run(root), self.assertRaisesRegex(RunnerError, "already works on"):
            with hold_run(self.project / "same"):
                pass

    @unittest.skipIf(os.name == "nt", "creating links needs special rights on Windows")
    def test_scenarios_work_on_copies_of_the_scratch_folder(self) -> None:
        from opengams.lang.external import use_scratch_dir

        outside = self.project / "outside.txt"
        outside.write_text("9\n")
        self._append_run_code(f"""
$iftheni %task%==Baseline
$call cd %gams.scrdir% && mkdir sub && echo 7 > probe.txt && ln -s probe.txt relative.txt && ln -s %gams.scrdir%probe.txt absolute.txt
$call cd %gams.scrdir% && ln -s ../probe.txt sub/up.txt && ln -s sub folder && ln -s later.txt later && ln -s '{outside}' outside.txt
$else
$if exist "%gams.scrdir%scenario.txt" $abort scenario scratch was shared
$call cd %gams.scrdir% && echo %shk_file% > probe.txt && echo later > later.txt
$call cd %gams.scrdir% && cat relative.txt absolute.txt folder/up.txt later outside.txt > scenario.txt && cp scenario.txt "%gams.workdir%seen.txt"
$endif
""")
        with tempfile.TemporaryDirectory() as scratch, use_scratch_dir(scratch):
            result = run_project(self.project, scenarios=("numtest", "extra"), jobs=2, **self.options)
            self.assertEqual((Path(scratch) / "probe.txt").read_text(), "7\n")
            self.assertFalse((Path(scratch) / "scenario.txt").exists())
        for name in ("numtest", "extra"):
            seen = (result.run_dir / "workspace_scenarios" / name / "seen.txt").read_text().split()
            self.assertEqual(seen, [name, name, name, "later", "9"])

    def test_parallel_sensitivity_draws_isolate_baseline_scratch(self) -> None:
        self._append_run_code("""
$iftheni %task%==Baseline
$ifthen exist "../state.json"
execute_unload '%gams.scrdir%baseline_probe.gdx', shock_val;
$else
$if not exist "%gams.scrdir%baseline_probe.gdx" $abort missing baseline scratch
$if exist "%gams.scrdir%draw_leak.gdx" $abort scratch leaked
execute_unload '%gams.scrdir%draw_leak.gdx', shock_val;
$endif
$endif
""")
        options = dict(self.options, to_year=2015, scenarios=(), sam_sensitivity=True,
                       sensitivity_perturbations=4, sensitivity_epsilon=0.05)
        two = run_project(self.project, jobs=2, **options)

        four = run_project(self.project, jobs=4, **options)
        single = run_project(self.project, jobs=2, **dict(options, sensitivity_perturbations=1))
        self.assertTrue(single.sam_sensitivity.to_dict()["perturbations"][0]["solved"])
        self.assertTrue(all(d["solved"] for d in two.sam_sensitivity.to_dict()["perturbations"]))
        self.assertEqual(four.sam_sensitivity.to_dict(), two.sam_sensitivity.to_dict())

    def test_cli_default_stops_before_later_scenario_side_effects(self) -> None:
        from opengams.cli import main

        marker = self.project.parent / "extra.txt"
        self._append_run_code(f"""
$iftheni %shk_file%==numtest
abort 'scenario fails';
$endif
$iftheni %shk_file%==extra
file marker / '{marker}' /;
put marker; put 'extra'; putclose marker;
$endif
""")
        with mock.patch("sys.stderr"):
            status = main([
                "manage", "run", str(self.project), "--country", "SYN", "--to", "2016",
                "--scenarios", "numtest,extra", "--trust-model", "--skip-preflight", "--json",
            ])
        self.assertEqual(status, 2)
        self.assertFalse(marker.exists())
        run_dir = next((self.project / "runs").iterdir())
        state = json.loads((run_dir / STATE_FILENAME).read_text())
        self.assertEqual(state["steps"]["scenario:numtest"]["status"], "failed")
        self.assertEqual(state["steps"]["scenario:extra"]["status"], "pending")
        self.assertFalse((run_dir / "workspace_scenarios" / "extra").exists())
        provenance = json.loads((run_dir / PROVENANCE_FILENAME).read_text())
        self.assertNotIn("jobs", provenance["settings"])
        self.assertNotIn("scenario:extra", provenance["steps"])

    def test_results_are_published_in_order_and_resumed_after_a_failure(self) -> None:
        # Each scenario waits for the file of the next one, so they finish in reverse order.
        self._append_run_code(f"""
$iftheni %task%==Baseline
$call echo 7 > %gams.scrdir%probe.txt
$else
scalar probe /
$include %gams.scrdir%probe.txt
/;
$endif
$iftheni %shk_file%==first
{self.call} wait middle
$endif
$iftheni %shk_file%==numtest
{self.call} wait last
{self.call} touch middle
$if not exist "../../../../fixed" $abort synthetic scenario failure
$endif
$iftheni %shk_file%==extra
{self.call} touch last
$endif
""")
        with self.assertRaisesRegex(OpenGAMSError, "synthetic scenario failure"):
            run_project(self.project, scenarios=("first", "numtest", "extra"), jobs=3, **self.options)
        run_dir, = (self.project / "runs").iterdir()
        state = json.loads((run_dir / STATE_FILENAME).read_text())
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["steps"]["scenario:first"]["status"], "completed")
        self.assertEqual(state["steps"]["scenario:numtest"]["status"], "failed")
        self.assertEqual(state["steps"]["scenario:extra"]["status"], "pending")
        self.assertFalse((run_dir / "outputs" / "scenario_extra.gdx").exists())
        self.assertFalse((run_dir / FOLDER).exists())
        provenance = json.loads((run_dir / PROVENANCE_FILENAME).read_text())
        self.assertEqual(provenance["settings"]["jobs"], 3)
        self.assertNotIn("scenario:extra", provenance["steps"])

        (self.project / "fixed").touch()
        resumed = run_project(self.project, resume_dir=run_dir, **self.options)
        self.assertEqual(list(resumed.scenario_gdxs), ["first", "numtest", "extra"])
        self.assertTrue(resumed.steps["scenario:first"].resumed_from_checkpoint)
        self.assertFalse(resumed.steps["scenario:extra"].resumed_from_checkpoint)

    def _block_scenarios(self) -> None:
        """Scenarios write the numbers of their worker and of a program it started, then wait."""
        self._append_run_code(f"\n$iftheni not %task%==Baseline\n{self.call} block %shk_file%\n$endif\n")

    def _blocked_pids(self) -> list[int]:
        files = [self.project / "one.pids", self.project / "two.pids"]
        self._wait_until(lambda: all(f.exists() for f in files))
        return [int(pid) for f in files for pid in f.read_text().split()]

    def _start_blocked_run(self) -> tuple[subprocess.Popen[str], list[int]]:
        """Start three scenarios with two workers from a plain script; return it and the processes of both workers."""
        self._block_scenarios()
        script = self.project / "run_it.py"  # without a __main__ guard, on purpose
        script.write_text(
            f"import signal, sys, threading, _thread; sys.path[:0] = {sys.path!r}\nfrom opengams.cli import main\n"
            # nohup and shells without job control ignore some of these for all that they start
            "signal.signal(signal.SIGINT, signal.default_int_handler)\n"
            "for name in ('SIGTERM', 'SIGHUP'):\n"
            "    if hasattr(signal, name): signal.signal(getattr(signal, name), signal.SIG_DFL)\n"
            # Windows cannot send Ctrl-C to a single process, so a line of input stands for it there.
            "keys = threading.Thread(target=lambda: [_thread.interrupt_main() for _ in sys.stdin])\nkeys.start()\n"
            f"code = main(['manage', 'run', {str(self.project)!r}, '--country', 'SYN', '--to', '2015', '-j', '2',\n"
            "             '--scenarios', 'one,two,three', '--trust-model', '--skip-preflight'])\n"
            "if code == 130: print('stopped', file=sys.stderr, flush=True)\nkeys.join()\nsys.exit(code)\n"
        )
        temporary = self.project / "temporary"
        temporary.mkdir()
        run = subprocess.Popen(
            [sys.executable, str(script)], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            start_new_session=os.name != "nt",
            env={**os.environ, **dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(temporary))},
        )
        self.addCleanup(run.communicate)
        self.addCleanup(run.kill)
        return run, self._blocked_pids()

    @staticmethod
    def _ctrl_c(run: subprocess.Popen[str]) -> None:
        if os.name == "nt":
            assert run.stdin is not None
            run.stdin.write("\n")
            run.stdin.flush()
        else:
            os.killpg(run.pid, signal.SIGINT)

    def _wait_until(self, condition) -> None:
        deadline = time.monotonic() + 60
        while not condition():
            self.assertLess(time.monotonic(), deadline, "condition not met in time")
            time.sleep(0.01)

    @staticmethod
    def _alive(pid: int) -> bool:
        if os.name == "nt":
            return str(pid) in subprocess.run(["tasklist", "/NH", "/FI", f"PID eq {pid}"], capture_output=True, text=True).stdout
        status = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        return bool(status) and not status.startswith("Z")

    def test_workers_end_with_a_killed_parent_and_the_run_resumes(self) -> None:
        run, pids = self._start_blocked_run()
        run.kill()
        run.wait()  # it holds the run until it is gone
        self._wait_until(lambda: not any(map(self._alive, pids)))
        self.assertFalse((self.project / "three.pids").exists())
        run_dir, = (self.project / "runs").iterdir()
        self.assertTrue(list((run_dir / FOLDER).glob("*.lock")))
        (self.project / "go").touch()
        resumed = run_project(self.project, resume_dir=run_dir, **dict(self.options, to_year=2015))
        self.assertEqual(list(resumed.scenario_gdxs), ["one", "two", "three"])
        self.assertFalse((run_dir / FOLDER).exists())

    def test_programs_of_killed_workers_block_a_resume(self) -> None:
        run, pids = self._start_blocked_run()
        if os.name != "nt":
            os.kill(run.pid, signal.SIGSTOP)  # so that it cannot clean up after the workers
            os.waitpid(run.pid, os.WUNTRACED)  # until it has really stopped
        workers, programs = pids[::2], pids[1::2]
        for pid in (*workers, run.pid):
            os.kill(pid, 9)
        run.wait()  # it holds the run until it is gone
        run_dir, = (self.project / "runs").iterdir()
        self._wait_until(lambda: not any(map(self._alive, workers)))
        if os.name != "nt":  # Windows ends them with the workers
            self.assertTrue(all(map(self._alive, programs)))
            for _ in range(2):  # the first refusal leaves what the second one needs
                with self.assertRaisesRegex(
                    RunnerError, rf"scenario:(one \(process {programs[0]}\)|two \(process {programs[1]}\)) of an earlier run"
                ):
                    with hold_run(run_dir, seconds=0):
                        pass
        (self.project / "go").touch()
        self._wait_until(lambda: not any(map(self._alive, programs)))
        resumed = run_project(self.project, resume_dir=run_dir, jobs=2, **dict(self.options, to_year=2015))
        self.assertEqual(list(resumed.scenario_gdxs), ["one", "two", "three"])

    @unittest.skipIf(os.name == "nt", "Windows ends the programs with their worker")
    def test_message_names_only_programs_that_still_work(self) -> None:
        lock = self.project / "1.lock"
        lock.write_text("scenario:one\n10")
        listing = mock.Mock(stdout="   10    10 Z\n   11    10 S+\n   12     9 S\n")
        with mock.patch("opengams.manage.workers.subprocess.run", return_value=listing):
            self.assertEqual(_programs(lock), "scenario:one (process 11)")

    def _lines_before(self, stream: Any, last: str) -> list[str]:
        lines = []
        for line in stream:
            if line == last:
                return lines
            lines.append(line)
        self.fail("The program ended too early:\n" + "".join(lines))

    def test_reading_the_output_ends_with_the_program(self) -> None:
        self.assertEqual(self._lines_before(io.StringIO("a\nstopped\n"), "stopped\n"), ["a\n"])
        with self.assertRaisesRegex(AssertionError, "ended too early:\nTraceback"):
            self._lines_before(io.StringIO("Traceback\n"), "stopped\n")

    def test_first_ctrl_c_waits_and_second_ends_the_workers(self) -> None:
        run, pids = self._start_blocked_run()
        self._ctrl_c(run)
        assert run.stderr is not None
        message = next(line for line in run.stderr if line.startswith("Waiting for"))
        self.assertIn("scenario:one, scenario:two to finish; the results are kept", message)
        self.assertTrue(all(map(self._alive, pids)))
        self._ctrl_c(run)
        rest = self._lines_before(run.stderr, "stopped\n")
        self.assertFalse(any(map(self._alive, pids)))
        run.communicate(timeout=30)
        self.assertEqual(run.returncode, 130)
        self.assertNotIn("Traceback", "".join(rest))
        self.assertIn("Stopped. To go on with the steps that are left: opengams manage run ", rest[-1])
        self.assertIn(" --resume ", rest[-1])
        self.assertFalse((self.project / "three.pids").exists())
        self.assertEqual(list((self.project / "temporary").glob("opengams-*")), [])  # solver libraries leave others
        run_dir, = (self.project / "runs").iterdir()
        self.assertFalse((run_dir / FOLDER).exists())
        self.assertEqual(json.loads((run_dir / STATE_FILENAME).read_text())["status"], "interrupted")

    def test_cli_names_the_scenario_whose_worker_died(self) -> None:
        from opengams.cli import main

        self._append_run_code(f"""
$iftheni %shk_file%==numtest
$onEmbeddedCode Python:
import os, subprocess, sys, time
tool = {str(self.project / "model_tool.py")!r}
if sys.argv[0] == "-c":  # in a worker, not in the process of the tests
    subprocess.Popen([sys.executable, tool, "block", "program"])
    while not os.path.exists(os.path.join(os.path.dirname(tool), "program.pids")):
        time.sleep(0.01)
    os.kill(os.getpid(), 9)  # the worker, but not the program it has started
$offEmbeddedCode
$endif
$iftheni %shk_file%==first
{self.call} wait dead
$endif
""")
        run_one = Workers._run

        def run_and_signal(workers: Workers, name: str, *rest: Any) -> tuple[str, Any]:
            outcome = run_one(workers, name, *rest)
            if name == "scenario:numtest":
                (self.project / "dead").touch()  # the first scenario still runs when the second one dies
            return outcome

        with mock.patch.object(Workers, "_run", run_and_signal), mock.patch("sys.stderr", io.StringIO()) as stderr:
            status = main(["manage", "run", str(self.project), "--country", "SYN", "--to", "2015", "--jobs", "2",
                           "--scenarios", "first,numtest,extra", "--trust-model", "--skip-preflight"])
        self.assertEqual(status, 2)
        self._wait_until(lambda: not self._alive(int((self.project / "program.pids").read_text().split()[1])))
        code = "9)." if os.name == "nt" else "-9). The system may have run out of memory"
        self.assertIn(f"OpenGAMS Error: The process that ran scenario:numtest ended unexpectedly (exit code {code}",
                      stderr.getvalue())
        run_dir, = (self.project / "runs").iterdir()
        state = json.loads((run_dir / STATE_FILENAME).read_text())
        self.assertEqual({name: step["status"] for name, step in state["steps"].items() if ":" in name},
                         {"scenario:first": "completed", "scenario:numtest": "failed", "scenario:extra": "pending"})
        self.assertFalse((run_dir / "workspace_scenarios" / "extra").exists())  # not started after the failure
        self.assertFalse((run_dir / FOLDER).exists())

    def test_nothing_after_the_result_of_a_scenario_counts(self) -> None:
        self._append_run_code("""
$iftheni %shk_file%==one
$onEmbeddedCode Python:
import atexit, logging, threading
late = lambda: logging.getLogger("opengams.test").warning("late")
threading.Thread(target=lambda: (threading.main_thread().join(), late())).start()
atexit.register(late)
$offEmbeddedCode
$endif
""")
        result = run_project(self.project, scenarios=("one", "two", "three"), jobs=2, **self.options)
        self.assertEqual(list(result.scenario_gdxs), ["one", "two", "three"])

    def test_worker_that_exits_or_never_ran_gives_an_error(self) -> None:
        from opengams.manage import workers

        # This worker ends its messages first, and itself only when the parent waits for that.
        waited = self.project / "waited"
        start = f"import os, time\nos.close(1)\nwhile not os.path.exists({str(waited)!r}): time.sleep(0.01)\nos._exit(1)"
        wait, kill, reserved = workers._wait_for_exit, workers._kill_group, []

        def wait_and_tell(process: subprocess.Popen[bytes], seconds: float) -> bool:
            waited.touch()
            return wait(process, seconds)

        def kill_and_look(pid: int) -> None:
            if hasattr(os, "waitid"):  # fails if the number is free, and may belong to another process
                reserved.append(os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None)
            kill(pid)

        with (
            mock.patch.object(workers, "_START", start), mock.patch.object(workers, "_wait_for_exit", wait_and_tell),
            mock.patch.object(workers, "_kill_group", kill_and_look),
        ):
            with self._workers() as pool:
                pool.add("one", print)
                pool.start()
                with self.assertRaisesRegex(RunnerError, r"ran one ended unexpectedly \(exit code 1\)\.$"):
                    pool.result("one")
                self.assertEqual(pool._busy, {})
                self.assertEqual(reserved, [True] if hasattr(os, "waitid") else [])
                with self.assertRaisesRegex(RunnerError, "two did not run"):
                    pool.result("two")

    def test_workers_find_the_package_after_a_change_of_folder(self) -> None:
        root = Path(__file__).resolve().parents[1]
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.project)
        (self.project / "opengams").mkdir()
        (self.project / "opengams" / "__init__.py").write_text("raise ImportError('another installed version')")
        others = [entry for entry in sys.path if entry and Path(entry).resolve() != root]
        with mock.patch.object(sys, "path", ["", *others]), self._workers() as workers:
            workers.add("one", _return, "value")
            workers.start()
            self.assertEqual(workers.result("one"), "value")

    def test_exceptions_survive_the_way_to_the_parent(self) -> None:
        from opengams.manage.workers import _pack, _restore

        located = EvaluationError("wrong", 3)
        located.locate(SourceOrigin("run.gms", 7))
        errors = [located, UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"), ImportError("no", name="x"),
                  SyntaxError("bad", ("f.py", 1, 2, "x y")), FileNotFoundError(errno.ENOENT, "gone", "a.gdx"),
                  FileNotFoundError(errno.ENOENT, "gone", "a.gdx", 3)]  # as Windows reports it
        for error in errors:
            with self.subTest(type(error).__name__):
                restored = _restore(*_pack(error))
                self.assertIs(type(restored), type(error))
                self.assertEqual((str(restored), restored.args, vars(restored)), (str(error), error.args, vars(error)))
                for name in ("errno", "filename", "winerror", "name", "reason", "lineno"):
                    self.assertEqual(getattr(restored, name, None), getattr(error, name, None))

    def test_a_second_call_leaves_a_working_run_alone(self) -> None:
        run, _ = self._start_blocked_run()
        run_dir, = (self.project / "runs").iterdir()
        for jobs in (1, 2):
            with self.assertRaisesRegex(RunnerError, "OpenGAMS already works on"):
                run_project(self.project, resume_dir=run_dir, jobs=jobs, **dict(self.options, to_year=2015))
        (self.project / "go").touch()
        run.communicate(timeout=60)
        state = json.loads((run_dir / STATE_FILENAME).read_text())
        self.assertEqual((run.returncode, state["status"]), (0, "completed"))
        self.assertEqual(sorted(p.name for p in (run_dir / "outputs").glob("scenario_*")),
                         ["scenario_one.gdx", "scenario_three.gdx", "scenario_two.gdx"])
        self.assertFalse((run_dir / FOLDER).exists())

    def test_every_public_call_holds_its_run_until_all_is_written(self) -> None:
        from opengams.manage import runner

        options = dict(self.options, to_year=2015)
        write = runner._atomic_write_json
        refused = []

        def try_others(*_: Any) -> None:
            """Every second call is refused, also one from a callback of the first."""
            run_dir, = (self.project / "runs").iterdir()
            for jobs in (1, 2):
                with self.assertRaisesRegex(RunnerError, "already works on"):
                    run_project(self.project, resume_dir=run_dir, jobs=jobs, **options)
                with self.assertRaisesRegex(RunnerError, "already works on"):
                    run_sam_sensitivity(self.project, run_dir, baseline_gdx=run_dir / "outputs" / "baseline.gdx", jobs=jobs)
            refused.append(json.loads((run_dir / STATE_FILENAME).read_text())["status"])

        def write_and_try(path: Path, content: Any) -> None:
            write(path, content)
            if path.exists() and path.parent.name != "project":
                try_others()

        for jobs in (1, 2):
            shutil.rmtree(self.project / "runs", ignore_errors=True)
            refused.clear()
            with mock.patch.object(runner, "_atomic_write_json", write_and_try):
                result = run_project(self.project, scenarios=("one",), jobs=jobs, sam_sensitivity=True,
                                     sensitivity_perturbations=1, progress_callback=try_others, **options)
            self.assertGreater(len(refused), 10)
            self.assertEqual([p.name for p in result.run_dir.glob(".*")], [])

            refused.clear()
            with mock.patch.object(runner, "_atomic_write_json", write_and_try):
                run_sam_sensitivity(self.project, result.run_dir, baseline_gdx=result.baseline_gdx, country="SYN",
                                    to_year=2015, num_perturbations=1, jobs=jobs, progress_callback=try_others)
            self.assertEqual(set(refused[1:-2]), {"running"})  # from the first change to the report
            self.assertEqual(refused[-1], "completed")
            self.assertEqual([p.name for p in result.run_dir.glob(".*")], [])

    @unittest.skipIf(os.name == "nt", "every disk can keep others from opening a file there")
    def test_disk_without_locks(self) -> None:
        options = dict(self.options, to_year=2015, scenarios=("one", "two"))
        used = []

        def no_locks(descriptor: int, *_: Any) -> None:
            used.append(descriptor)
            raise OSError(errno.ENOLCK, "No locks available")

        with mock.patch("fcntl.flock", no_locks):
            with self.assertRaisesRegex(RunnerError, "has no file locks .* Run without -j"):
                run_project(self.project, jobs=2, **options)
            with self.assertRaises(OSError):
                os.fstat(used[0])
            self.assertEqual(list((self.project / "runs").iterdir()), [])
            run_dir = run_project(self.project, **options).run_dir
            with self.assertRaisesRegex(RunnerError, "has no file locks"):
                run_project(self.project, resume_dir=run_dir, jobs=2, **options)
            self.assertFalse((run_dir / FOLDER).exists())
            (run_dir / FOLDER).mkdir()  # copied from another disk
            (run_dir / FOLDER / "1.lock").touch()
            self.assertEqual(run_project(self.project, resume_dir=run_dir, **options).status, "completed")
            self.assertFalse((run_dir / FOLDER).exists())
        self.assertEqual(run_project(self.project, resume_dir=run_dir, jobs=2, **options).status, "completed")

    def test_only_one_call_at_a_time_holds_a_run(self) -> None:
        inside, leave = threading.Event(), threading.Event()

        def hold() -> None:
            with hold_run(self.project):
                inside.set()
                leave.wait(60)

        first = threading.Thread(target=hold)
        self.addCleanup(first.join)
        self.addCleanup(leave.set)
        first.start()
        self.assertTrue(inside.wait(60))
        for jobs in (1, 2):
            with self.assertRaisesRegex(RunnerError, "already works on"), hold_run(self.project, jobs):
                pass
        leave.set()
        first.join()
        with hold_run(self.project):
            pass

    @unittest.skipIf(os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0, "needs permissions that count")
    def test_folder_without_permission_is_not_taken_for_free(self) -> None:
        run_dir = run_project(self.project, scenarios=("one",), **self.options).run_dir

        def try_others(event: ProgressEvent) -> None:
            if event.event != "run_started":
                return
            run_dir.chmod(0o311)
            try:
                for jobs in (1, 2):
                    with self.assertRaisesRegex(RunnerError, "Cannot find out whether"):
                        run_project(self.project, resume_dir=run_dir, jobs=jobs, **self.options)
                    with self.assertRaisesRegex(RunnerError, "Cannot find out whether"):
                        run_sam_sensitivity(self.project, run_dir, baseline_gdx=run_dir / "outputs" / "baseline.gdx", jobs=jobs)
            finally:
                run_dir.chmod(0o755)
            tried.append(event)

        tried: list[ProgressEvent] = []
        run_project(self.project, resume_dir=run_dir, jobs=2, progress_callback=try_others, **self.options)
        self.assertEqual(len(tried), 1)

    @unittest.skipUnless(os.name == "nt", "other systems lock the folder")
    def test_only_an_open_file_means_that_a_run_is_busy(self) -> None:
        for number, message in ((32, "already works on"), (5, "Cannot find out whether")):
            with mock.patch("_winapi.CreateFile", side_effect=PermissionError(errno.EACCES, "no", None, number)):
                with self.assertRaisesRegex(RunnerError, message), hold_run(self.project):
                    pass

    def test_sensitivity_holds_a_folder_that_is_not_there_yet(self) -> None:
        baseline = run_project(self.project, scenarios=(), **self.options).baseline_gdx
        refused = []

        def try_other(event: ProgressEvent) -> None:
            if event.event == "sensitivity_started":
                with self.assertRaisesRegex(RunnerError, "already works on"):
                    run_sam_sensitivity(self.project, new, baseline_gdx=baseline)
                refused.append(event)

        for jobs in (1, 2):
            new = self.project / "elsewhere" / str(jobs)
            run_sam_sensitivity(self.project, new, baseline_gdx=baseline, country="SYN", to_year=2015, num_perturbations=1,
                                jobs=jobs, progress_callback=try_other)
            self.assertTrue((new / "sam_sensitivity.json").exists())
        self.assertEqual(len(refused), 2)
        with self.assertRaisesRegex(RunnerError, "Baseline GDX not found"):
            run_sam_sensitivity(self.project, self.project / "not" / "there", baseline_gdx=self.project / "missing.gdx")
        self.assertFalse((self.project / "not").exists())

    def test_two_calls_into_the_same_new_folder(self) -> None:
        from opengams.manage import runner

        baseline = run_project(self.project, scenarios=(), **self.options).baseline_gdx
        hold = runner.hold_run

        def hold_together(*args: Any) -> Any:
            barrier.wait(60)
            return hold(*args)

        def call(folder: Path, jobs: int) -> None:
            try:
                run_sam_sensitivity(self.project, folder, baseline_gdx=baseline, country="SYN", to_year=2015,
                                    num_perturbations=1, jobs=jobs)
                ended.append("ok")
            except Exception as exc:
                ended.append(str(exc).partition(" on ")[0])

        for jobs in (1, 2):
            for number in range(4):
                barrier, ended = threading.Barrier(2), []
                folder = self.project / "elsewhere" / f"{jobs}-{number}"
                threads = [threading.Thread(target=call, args=(folder, jobs)) for _ in range(2)]
                with mock.patch.object(runner, "hold_run", hold_together):
                    for thread in threads:
                        thread.start()
                    for thread in threads:
                        thread.join()
                self.assertIn("ok", ended)
                self.assertLessEqual(set(ended), {"OpenGAMS already works", "ok"})  # one can start after the other
                self.assertTrue((folder / "sam_sensitivity.json").exists())

    def test_interrupt_before_any_step_changes_nothing(self) -> None:
        options = dict(self.options, to_year=2015)
        complete = run_project(self.project, scenarios=("one", "two"), sam_sensitivity=True, sensitivity_perturbations=1,
                               **options)
        self.assertEqual(len(json.loads((complete.run_dir / PROVENANCE_FILENAME).read_text())["steps"]), 4)

        def files() -> dict[Path, bytes]:
            return {path: path.read_bytes() for path in complete.run_dir.rglob("*") if path.is_file()}

        def interrupt(event: ProgressEvent) -> None:
            if event.event == "step_skipped" and event.step == step:
                raise KeyboardInterrupt

        before = files()
        for jobs in (1, 2):
            for step in complete.steps:
                with self.assertRaises(KeyboardInterrupt):
                    run_project(self.project, resume_dir=complete.run_dir, jobs=jobs, progress_callback=interrupt, **options)
                changed = [path.name for path, content in files().items() if before.get(path) != content]
                self.assertEqual((changed, len(files())), ([], len(before)), (jobs, step))

    def test_interrupt_while_the_workspace_is_hashed(self) -> None:
        from opengams.manage import runner

        self._append_run_code("""
$iftheni %task%==Baseline
$echo * a file that belongs to the workspace from now on > made.inc
$endif
""")
        compute = runner._compute_workspace_manifest_sha256

        def interrupt(run_dir: Path, **options: Any) -> str:
            seen.append(run_dir)
            if len(seen) == number:
                raise KeyboardInterrupt
            return compute(run_dir, **options)

        for number in (2, 3, 4):  # after data, the baseline and the scenario; the first one is before all steps
            seen: list[Path] = []
            with mock.patch.object(runner, "_compute_workspace_manifest_sha256", interrupt):
                with self.assertRaises(KeyboardInterrupt):
                    run_project(self.project, scenarios=("one",), **self.options)
            resumed = run_project(self.project, resume_dir=seen[0], **self.options)
            self.assertEqual((resumed.status, list(resumed.scenario_gdxs)), ("completed", ["one"]))

    def test_provenance_keeps_the_steps_of_earlier_calls(self) -> None:
        self._append_run_code("""
$iftheni %shk_file%==one
$if not exist "../../../../fixed" $abort synthetic scenario failure
$endif
""")
        (self.project / "fixed").touch()
        run_dir = run_project(self.project, scenarios=("one", "two"), **self.options).run_dir
        (self.project / "fixed").unlink()
        (run_dir / "outputs" / "scenario_one.gdx").unlink()  # so that a resume repeats it
        with self.assertRaisesRegex(OpenGAMSError, "synthetic scenario failure"):
            run_project(self.project, resume_dir=run_dir, **self.options)
        state = json.loads((run_dir / STATE_FILENAME).read_text())
        provenance = json.loads((run_dir / PROVENANCE_FILENAME).read_text())
        for steps in (state["steps"], provenance["steps"]):
            self.assertEqual({name: step["status"] for name, step in steps.items()},
                             {"data": "completed", "baseline": "completed", "scenario:one": "failed", "scenario:two": "completed"})

    @unittest.skipIf(os.name == "nt", "Windows does not rename a folder with an open file in it")
    def test_run_does_not_write_into_a_folder_that_took_its_place(self) -> None:
        ours = run_project(self.project, scenarios=("one",), **self.options).run_dir
        other = run_project(self.project, scenarios=("two",), **self.options).run_dir
        (other / FOLDER).mkdir()

        def files(folder: Path) -> dict[Path, bytes]:
            return {path.relative_to(folder): path.read_bytes() for path in folder.rglob("*") if path.is_file()}

        def swap(event: ProgressEvent) -> None:
            if event.event == when and not ours.with_name("moved").exists():
                ours.rename(ours.with_name("moved"))
                other.rename(ours)

        before = files(other)

        def resume() -> None:
            run_project(self.project, resume_dir=ours, jobs=2, sam_sensitivity=True, sensitivity_perturbations=1,
                        progress_callback=swap, **self.options)

        def alone() -> None:
            run_sam_sensitivity(self.project, ours, baseline_gdx=ours / "outputs" / "baseline.gdx", country="SYN",
                                num_perturbations=1, progress_callback=swap)

        calls = [(alone, "sensitivity_started")]
        calls += [(resume, name) for name in ("run_started", "sensitivity_started", "sensitivity_draw_completed",
                                              "sensitivity_completed", "reports_started", "reports_completed")]
        for call, when in calls:
            with self.assertRaisesRegex(RunnerError, "was renamed or replaced"):
                call()
            self.assertTrue(files(ours) == before, when)  # a list of the differences can take minutes
            self.assertTrue((ours / FOLDER).exists())
            ours.rename(other)
            ours.with_name("moved").rename(ours)

    def test_worker_that_does_not_end_normally_has_failed(self) -> None:
        for how, code in (("exit", 3), *(() if os.name == "nt" else (("kill", -9),))):
            with self._workers() as workers:
                workers.add("one", _end_after_the_result, how)
                workers.start()
                with self.assertRaisesRegex(RunnerError, rf"ran one ended unexpectedly \(exit code {code}\)"):
                    workers.result("one")

        self._append_run_code("""
$iftheni %shk_file%==one
$onEmbeddedCode Python:
import atexit, os, sys
if sys.argv[0] == "-c" and not os.path.exists(os.environ["OPENGAMS_TEST_ONCE"]):  # in a worker, the first time
    open(os.environ["OPENGAMS_TEST_ONCE"], "w").close()
    atexit.register(os._exit, 3)
$offEmbeddedCode
$endif
""")
        with mock.patch.dict(os.environ, OPENGAMS_TEST_ONCE=str(self.project / "once")):
            with self.assertRaisesRegex(RunnerError, "scenario:one ended unexpectedly"):
                run_project(self.project, scenarios=("one", "two"), jobs=2, **self.options)
            run_dir, = (self.project / "runs").iterdir()
            resumed = run_project(self.project, resume_dir=run_dir, jobs=2, **self.options)
        self.assertFalse(resumed.steps["scenario:one"].resumed_from_checkpoint)
        self.assertEqual(list(resumed.scenario_gdxs), ["one", "two"])

    @unittest.skipUnless(hasattr(os, "fork"), "needs fork")
    def test_forked_child_does_not_hide_the_end_of_its_worker(self) -> None:
        self.addCleanup((self.project / "go").touch)
        with self._workers() as workers:
            workers.add("one", _die_with_a_forked_child, self.project)
            workers.start()
            with self.assertRaisesRegex(RunnerError, r"ran one ended unexpectedly \(exit code -9\)"):
                workers.result("one")
        self.assertFalse((self.project / "gave up").exists())

    def test_interrupted_sensitivity_is_finished_later(self) -> None:
        from opengams.manage import runner

        write = runner._atomic_write_json
        options = dict(self.options, to_year=2015)
        wanted = dict(sensitivity_perturbations=1, sensitivity_epsilon=0.05, sensitivity_threshold=0.2)

        def stop_at_report(path: Path, content: Any) -> None:
            if path.name == "sam_sensitivity.json":
                raise KeyboardInterrupt
            write(path, content)

        for jobs in (1, 2):
            shutil.rmtree(self.project / "runs", ignore_errors=True)
            with mock.patch.object(runner, "_atomic_write_json", stop_at_report), self.assertRaises(KeyboardInterrupt):
                run_project(self.project, scenarios=("one",), jobs=jobs, sam_sensitivity=True, **wanted, **options)
            run_dir, = (self.project / "runs").iterdir()
            result = run_project(self.project, resume_dir=run_dir, jobs=jobs, **options)  # does not ask for it again
            report = json.loads((run_dir / "sam_sensitivity.json").read_text())
            self.assertEqual((report["num_perturbations"], report["epsilon"], report["threshold"]), (1, 0.05, 0.2))
            self.assertIsNotNone(result.sam_sensitivity)
            finished = json.loads((run_dir / STATE_FILENAME).read_text())
            self.assertNotIn("unfinished", finished)
            self.assertIsNone(run_project(self.project, resume_dir=run_dir, jobs=jobs, **options).sam_sensitivity)

            def alone() -> None:
                run_sam_sensitivity(self.project, run_dir, baseline_gdx=result.baseline_gdx, country="SYN", to_year=2015,
                                    num_perturbations=1, jobs=jobs)

            before = json.loads((run_dir / STATE_FILENAME).read_text())
            for _ in range(2):
                with mock.patch.object(runner, "_atomic_write_json", stop_at_report), self.assertRaises(KeyboardInterrupt):
                    alone()
                self.assertEqual(json.loads((run_dir / STATE_FILENAME).read_text())["status"], "interrupted")
            alone()
            self.assertEqual(json.loads((run_dir / STATE_FILENAME).read_text()), before)

    def test_full_disk_is_reported_as_such(self) -> None:
        full = OSError(errno.ENOSPC, "No space left on device")
        with mock.patch.object(Path, "touch", side_effect=full), self.assertRaisesRegex(OSError, "No space left"):
            run_project(self.project, scenarios=("one",), **self.options)
        with mock.patch("os.listdir", side_effect=OSError(errno.EMFILE, "Too many open files")):
            with self.assertRaisesRegex(OSError, "Too many open files"):
                run_project(self.project, scenarios=("one",), **self.options)
        self.assertEqual(list((self.project / "runs").iterdir()), [])

    def test_interrupted_write_leaves_no_file(self) -> None:
        from opengams.manage import runner

        with mock.patch("json.dump", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            runner._atomic_write_json(self.project / "new" / "state.json", {})
        self.assertEqual(list((self.project / "new").iterdir()), [])

    def test_ctrl_c_keeps_the_scenarios_that_were_running(self) -> None:
        run, _ = self._start_blocked_run()
        self._ctrl_c(run)
        assert run.stderr is not None
        next(line for line in run.stderr if line.startswith("Waiting for"))
        (self.project / "go").touch()
        run.communicate(timeout=60)
        self.assertNotEqual(run.returncode, 0)
        run_dir, = (self.project / "runs").iterdir()
        state = json.loads((run_dir / STATE_FILENAME).read_text())
        statuses = [state["steps"][f"scenario:{name}"]["status"] for name in ("one", "two", "three")]
        self.assertEqual((state["status"], statuses), ("interrupted", ["completed", "completed", "pending"]))
        provenance = json.loads((run_dir / PROVENANCE_FILENAME).read_text())
        self.assertEqual(provenance["steps"]["scenario:two"]["status"], "completed")
        resumed = run_project(self.project, resume_dir=run_dir, jobs=2, **dict(self.options, to_year=2015))
        self.assertEqual([resumed.steps[f"scenario:{name}"].resumed_from_checkpoint for name in ("one", "two", "three")],
                         [True, True, False])
        self.assertEqual(list(resumed.scenario_gdxs), ["one", "two", "three"])

    @unittest.skipIf(os.name == "nt", "Windows ends a process without asking it")
    def test_a_run_that_is_told_to_end_cleans_up(self) -> None:
        self.addCleanup(signal.signal, signal.SIGHUP, signal.signal(signal.SIGHUP, signal.SIG_IGN))  # as nohup does
        for number in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(number):
                run, pids = self._start_blocked_run()
                os.kill(run.pid, number)
                _, output = run.communicate(timeout=60)
                self.assertEqual(run.returncode, 128 + number)
                self.assertTrue(output.endswith(f"\nOpenGAMS was ended by {number.name}.\n"), output)
                self.assertNotIn("Traceback", output)
                self._wait_until(lambda: not any(map(self._alive, pids)))
                self.assertEqual(list((self.project / "temporary").glob("opengams-*")), [])
                run_dir, = (self.project / "runs").iterdir()
                state = json.loads((run_dir / STATE_FILENAME).read_text())
                self.assertEqual((state["status"], state["error"]), ("interrupted", number.name))
                self.assertFalse((run_dir / FOLDER).exists())
                shutil.rmtree(self.project / "runs")
                shutil.rmtree(self.project / "temporary")
                for path in self.project.glob("*.pids"):
                    path.unlink()

    @unittest.skipIf(os.name == "nt", "Windows has no SIGHUP")
    def test_signals_that_the_caller_handles_stay_with_the_caller(self) -> None:
        self.addCleanup(signal.signal, signal.SIGHUP, signal.signal(signal.SIGHUP, signal.SIG_IGN))  # as nohup does
        with self._workers() as workers:
            workers.add("one", print)
            workers.start()
            self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
            self.assertNotEqual(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)
        self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
        self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)

    def test_copies_of_the_scratch_folder_go_with_their_worker(self) -> None:
        with self._workers() as workers:
            for name in ("first", "second", "third"):
                workers.add(name, _leave_a_program if name == "second" else _make_folder, self.project / name)
            (self.project / "go").touch()
            workers.start()
            for name in ("first", "second", "third"):
                workers.result(name)
            for thread in workers._threads:
                thread.join()
            left = [path.name for path in Path(workers._scratch.name).iterdir()]
            (self.project / "end").touch()
            self._wait_until(lambda: all(map(_is_free, workers.folder.glob("*.lock"))))
        # Windows ends such a program with its worker unless the worker lets it go, and it holds no lock there.
        self.assertEqual(left, [] if os.name == "nt" else ["1"])

    def test_nothing_starts_while_a_failed_worker_is_tidied_up(self) -> None:
        from opengams.manage import workers as module

        remove = module._remove
        left = []

        def look(folder: Path) -> None:
            left.append(len(workers._waiting))
            remove(folder)

        with mock.patch.object(module, "_remove", look), self._workers() as workers:
            workers.add("one", _end_after_the_result, "exit")
            workers.add("two", _make_folder, self.project / "two")
            workers.start()
            with self.assertRaisesRegex(RunnerError, "ran one ended"):
                workers.result("one")
            for thread in workers._threads:
                thread.join()
        self.assertEqual(left[0], 0)
        self.assertFalse((self.project / "two").exists())

    @unittest.skipIf(os.name == "nt", "Windows has no folders of this kind")
    def test_read_only_folders_are_removed(self) -> None:
        outside = self.project / "outside"
        outside.mkdir()
        outside.chmod(0o500)
        folder = self.project / "copy" / "a" / "b"
        folder.mkdir(parents=True)
        (folder / "file").touch()
        (folder / "link").symlink_to(outside)
        folder.chmod(0o500)
        folder.parent.chmod(0o500)
        folder.parent.parent.chmod(0o500)
        _remove(self.project / "copy")
        self.assertFalse((self.project / "copy").exists())
        self.assertEqual(outside.stat().st_mode & 0o777, 0o500)

    def test_worker_goes_on_without_its_number_in_the_lock_file(self) -> None:
        start = ("import errno, os, sys; sys.path[:] = sys.argv[2:]; from opengams.manage import workers\n"
                 "def full(*_): raise OSError(errno.ENOSPC, 'No space left on device')\n"
                 "os.write = full; workers._main(sys.argv[1])")
        (self.project / "go").touch()
        with mock.patch("opengams.manage.workers._START", start), self._workers() as workers:
            workers.add("one", _make_folder, self.project / "one")
            workers.start()
            workers.result("one")
        lock = self.project / "1.lock"
        lock.write_text("scenario:one")
        self.assertEqual(_programs(lock), "scenario:one (process unknown)")

    def test_what_a_run_was_asked_for_is_finished_by_a_plain_resume(self) -> None:
        from opengams.manage import runner

        reference = self.project / "reference"
        reference.mkdir()
        (reference / "macro.csv").write_text("variable,year,value\n", encoding="utf-8")
        options = dict(self.options, to_year=2015)
        for error, status in ((KeyboardInterrupt, "interrupted"), (MemoryError, "failed")):
            with mock.patch.object(runner, "_invoke_reports", side_effect=error), self.assertRaises(error):
                run_project(self.project, scenarios=(), reference_dir=reference, **options)
            run_dir = max((self.project / "runs").iterdir(), key=lambda path: path.stat().st_ctime_ns)
            state = json.loads((run_dir / STATE_FILENAME).read_text())
            self.assertEqual((state["status"], state["error"]), (status, error.__name__))
            with mock.patch.object(runner, "_invoke_reports", wraps=runner._invoke_reports) as reports:
                run_project(self.project, resume_dir=run_dir, **options)
                run_project(self.project, resume_dir=run_dir, **options)  # it is complete now
            self.assertEqual([call.kwargs["reference_dir"] for call in reports.call_args_list], [reference.resolve(), None])
            state = json.loads((run_dir / STATE_FILENAME).read_text())
            self.assertEqual((state["status"], state.keys() & {"error", "unfinished"}), ("completed", set()))

    def test_cli_reports_a_lack_of_memory_in_one_line(self) -> None:
        with mock.patch("opengams.manage.runner.run_project", side_effect=MemoryError):
            with contextlib.redirect_stderr(io.StringIO()) as output:
                self.assertEqual(main(["manage", "run", str(self.project)]), 2)
        self.assertEqual(output.getvalue(), "OpenGAMS Error: not enough memory\n")

    def test_unreadable_lock_folder_is_not_taken_for_empty(self) -> None:
        (self.project / FOLDER).mkdir()
        with mock.patch("os.listdir", side_effect=PermissionError(errno.EACCES, "Permission denied")):
            with self.assertRaises(PermissionError), hold_run(self.project):
                pass
        with hold_run(self.project):
            pass

    def test_two_quick_ctrl_c_end_the_workers(self) -> None:
        from opengams.manage import runner

        self._block_scenarios()
        write = runner._atomic_write_json
        pids = []

        def first(event: ProgressEvent) -> None:
            if event.event == "step_started" and event.step == "scenario:one":
                pids.extend(self._blocked_pids())
                signal.raise_signal(signal.SIGINT)

        def second(path: Path, content: Any) -> None:
            write(path, content)
            if content.get("status") == "interrupted":  # before the message that the run waits
                signal.raise_signal(signal.SIGINT)

        self.addCleanup(signal.signal, signal.SIGINT, signal.signal(signal.SIGINT, signal.default_int_handler))
        with (
            mock.patch.object(runner, "_atomic_write_json", second),
            self.assertNoLogs("opengams.manage.workers"),
            self.assertRaises(KeyboardInterrupt),
        ):
            run_project(self.project, scenarios=("one", "two"), jobs=2, progress_callback=first, **self.options)
        self._wait_until(lambda: not any(map(self._alive, pids)))
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)
        run_dir, = (self.project / "runs").iterdir()
        self.assertFalse((run_dir / FOLDER).exists())

    def test_first_ctrl_c_empties_the_queue_at_once(self) -> None:
        self.addCleanup(signal.signal, signal.SIGINT, signal.signal(signal.SIGINT, signal.default_int_handler))
        folders = [self.project / "first", self.project / "second"]
        with self._workers() as workers:
            for folder in folders:
                workers.add(folder.name, _make_folder, folder)
            workers.start()
            self._wait_until(folders[0].exists)
            with self.assertRaises(KeyboardInterrupt):
                signal.raise_signal(signal.SIGINT)
            (self.project / "go").touch()
            for thread in workers._threads:  # the interrupt is still being handled here
                thread.join()
        self.assertEqual([folder.exists() for folder in folders], [True, False])

    def test_ctrl_c_with_a_handler_of_the_caller(self) -> None:
        calls = []

        def handler(*_: Any) -> None:  # as in a program that only takes a note
            calls.append(len(workers._waiting))

        self.addCleanup(signal.signal, signal.SIGINT, signal.signal(signal.SIGINT, handler))
        for interrupts in (2, 1):
            folders = [self.project / f"first{interrupts}", self.project / f"second{interrupts}"]
            with self._workers() as workers:
                workers.add("first", _make_folder, folders[0])
                workers.add("second", _make_folder, folders[1])
                workers.start()
                self._wait_until(folders[0].exists)
                for _ in range(interrupts):
                    signal.raise_signal(signal.SIGINT)
                if interrupts == 1:
                    (self.project / "go").touch()
                    workers.result("first")
                with self.assertRaises(KeyboardInterrupt):
                    workers.result("second")
            self.assertFalse(folders[1].exists())
            self.assertIs(signal.getsignal(signal.SIGINT), handler)
        self.assertEqual(calls, [0, 0, 0])

    def test_workers_run_in_a_background_thread(self) -> None:
        results = []

        def run() -> None:
            results.append(run_project(self.project, scenarios=("one", "two"), jobs=2, **self.options))

        before = signal.getsignal(signal.SIGINT)
        thread = threading.Thread(target=run)
        thread.start()
        thread.join()
        self.assertEqual(list(results[0].scenario_gdxs), ["one", "two"])
        self.assertIs(signal.getsignal(signal.SIGINT), before)

    def test_worker_that_starts_during_an_interrupt_is_ended(self) -> None:
        popen = subprocess.Popen
        started = []

        def start(*args: Any, **options: Any) -> subprocess.Popen[bytes]:
            if args[0][0] != sys.executable:  # "ps", on macOS before Python 3.13
                return popen(*args, **options)
            started.append(popen(*args, **options))
            for done in (lambda: workers._interrupted, lambda: workers._stopped):  # Ctrl-C twice
                _thread.interrupt_main()
                self._wait_until(done)
            return started[0]

        self.addCleanup(signal.signal, signal.SIGINT, signal.signal(signal.SIGINT, signal.default_int_handler))
        with mock.patch("subprocess.Popen", start), self.assertRaises(KeyboardInterrupt):
            with self._workers() as workers:
                workers.add("one", print)
                workers.start()
                workers.result("one")
        self.assertEqual([process.returncode for process in started], [15 if os.name == "nt" else -9])

    def test_interrupt_does_not_take_back_a_completed_step(self) -> None:
        def interrupt(event: ProgressEvent) -> None:
            if event.event == "step_completed" and event.step == last:
                raise KeyboardInterrupt

        order = ["data", "baseline", "scenario:one", "scenario:two"]
        for jobs in (1, 2):
            for last in order[:3]:
                with self.subTest(jobs=jobs, last=last):
                    shutil.rmtree(self.project / "runs", ignore_errors=True)
                    with self.assertRaises(KeyboardInterrupt):
                        run_project(self.project, scenarios=("one", "two"), jobs=jobs, progress_callback=interrupt, **self.options)
                    run_dir, = (self.project / "runs").iterdir()
                    state = json.loads((run_dir / STATE_FILENAME).read_text())
                    done = [name for name in order if state["steps"][name]["status"] == "completed"]
                    self.assertEqual(done[:order.index(last) + 1], order[:order.index(last) + 1])
                    self.assertEqual(state["status"], "interrupted")
                    provenance = json.loads((run_dir / PROVENANCE_FILENAME).read_text())
                    self.assertEqual(sorted(provenance["steps"]), sorted(done))
                    resumed = run_project(self.project, resume_dir=run_dir, jobs=jobs, **self.options)
                    self.assertEqual([name for name in order if resumed.steps[name].resumed_from_checkpoint], done)
                    self.assertEqual(list(resumed.scenario_gdxs), ["one", "two"])

    def test_run_without_scenarios_resumes_without_them(self) -> None:
        run_dir = run_project(self.project, scenarios=(), **self.options).run_dir
        self.assertEqual(run_project(self.project, resume_dir=run_dir, **self.options).scenario_gdxs, {})

    def test_sensitivity_leaves_the_same_files_with_and_without_jobs(self) -> None:
        from opengams.lang.external import use_scratch_dir

        self._append_run_code("""
$iftheni %task%==Baseline
$if exist "../state.json" execute_unload '%gams.scrdir%probe.gdx', shock_val;
$if not exist "../state.json" $if not exist "%gams.scrdir%probe.gdx" $abort missing baseline scratch
$endif
""")
        options = dict(self.options, to_year=2015, sam_sensitivity=True, sensitivity_perturbations=2,
                       sensitivity_epsilon=0.05)

        def files(run_dir: Path) -> dict[str, Any]:
            found = {}
            for path in [run_dir / "sam_sensitivity.json", *(run_dir / "sensitivity").rglob("*")]:
                content = path.read_bytes() if path.suffix in (".gdx", ".json") else None
                found[path.relative_to(run_dir).as_posix()] = content
            return found

        first, repeated, failed = [], [], []
        for jobs in (1, 2):
            run_dir = run_project(self.project, scenarios=("one", "two"), jobs=jobs, **options).run_dir
            first.append(files(run_dir))
            of_the_user = [run_dir / name / "notes.txt" for name in (".workers", ".discarded-notes", ".baseline-scratch")]
            for path in of_the_user:
                path.parent.mkdir()
                path.touch()
            with (
                mock.patch("opengams.manage.runner._extract_sector_outputs", side_effect=KeyboardInterrupt),
                self.assertRaises(KeyboardInterrupt),
            ):
                run_project(self.project, resume_dir=run_dir, jobs=jobs, **options)
            self.assertEqual(json.loads((run_dir / STATE_FILENAME).read_text())["status"], "interrupted")  # not completed any more
            resumed = run_project(self.project, resume_dir=run_dir, jobs=jobs, **options)
            self.assertTrue(all(step.resumed_from_checkpoint for step in resumed.steps.values()))
            repeated.append(files(run_dir))
            with tempfile.TemporaryDirectory() as empty, use_scratch_dir(empty):  # as in a new process: the draws fail
                report = run_project(self.project, resume_dir=run_dir, jobs=jobs, **options).sam_sensitivity
            self.assertEqual(report.status, "failed")
            failed.append(files(run_dir))
            self.assertEqual(json.loads((run_dir / STATE_FILENAME).read_text())["status"], "completed")
            self.assertTrue(all(path.exists() for path in of_the_user))
            self.assertFalse((run_dir / FOLDER).exists())
        self.assertTrue(first[0] == first[1] == repeated[0] == repeated[1])
        self.assertNotEqual(failed[0], first[0])
        self.assertEqual(failed[0], failed[1])

    def test_names_that_differ_only_in_case_run_one_after_the_other(self) -> None:
        with mock.patch("opengams.manage.runner.Workers", wraps=Workers) as workers:
            result = run_project(self.project, scenarios=("extra", "Extra"), jobs=2, **self.options)
        self.assertEqual(workers.call_args.args[1], 1)
        self.assertEqual(list(result.scenario_gdxs), ["extra", "Extra"])

    def test_log_of_the_model_arrives_in_the_parent(self) -> None:
        self._append_run_code("\n$log note from %task% %shk_file%\n")
        with self.assertLogs("opengams", "INFO") as logs:
            run_project(self.project, scenarios=("one", "two"), jobs=2, **dict(self.options, to_year=2015))
        notes = {record.getMessage() for record in logs.records}
        self.assertLessEqual({"note from Simulation one", "note from Simulation two"}, notes)

    def test_parallel_failure_preserves_source_error_and_resumes(self) -> None:
        marker = self.project.parent / "abort-scenario"
        marker.touch()
        self._append_run_code(f"""
$iftheni %shk_file%==numtest
$if exist "{marker}" abort 'deliberate scenario abort';
$endif
""")
        options = dict(self.options, scenarios=("numtest", "extra"))
        with self.assertRaises(EvaluationError) as serial:
            run_project(self.project, **options)
        prior_runs = set((self.project / "runs").iterdir())
        with self.assertRaises(EvaluationError) as parallel:
            run_project(self.project, jobs=2, **options)
        expected, actual = serial.exception, parallel.exception
        self.assertIs(type(actual), type(expected))
        self.assertEqual(str(actual), str(expected))
        for name in ("message", "file", "line", "col", "include_chain", "located"):
            self.assertEqual(getattr(actual, name), getattr(expected, name))
        self.assertEqual(actual.file, "run.gms")
        self.assertGreater(actual.line, 0)
        (run_dir,) = set((self.project / "runs").iterdir()) - prior_runs
        self.assertEqual(Path(actual.step_result.log_path).parent, run_dir.resolve() / "logs")
        self.assertTrue(Path(actual.step_result.log_path).is_file())
        marker.unlink()
        self._assert_parallel_resume(run_dir, "failed")

    def test_parallel_sigint_resumes(self) -> None:
        def interrupt(event: ProgressEvent) -> None:
            if event.event == "step_started" and event.step.startswith("scenario:"):
                signal.raise_signal(signal.SIGINT)

        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)
        with self.assertRaises(KeyboardInterrupt):
            run_project(self.project, scenarios=("numtest", "extra"), jobs=2,
                        progress_callback=interrupt, **self.options)
        (run_dir,) = (self.project / "runs").iterdir()
        state = json.loads((run_dir / STATE_FILENAME).read_text())
        self.assertEqual((state["status"], state["steps"]["scenario:numtest"]["status"]), ("interrupted", "completed"))
        resumed = run_project(self.project, resume_dir=run_dir, jobs=2, **self.options)
        self.assertEqual((resumed.status, list(resumed.scenario_gdxs)), ("completed", ["numtest", "extra"]))
        self.assertTrue(resumed.steps["scenario:numtest"].resumed_from_checkpoint)

    def _assert_parallel_resume(self, run_dir: Path, status: str) -> None:
        state = json.loads((run_dir / STATE_FILENAME).read_text())
        self.assertEqual(state["status"], status)
        self.assertEqual(state["steps"]["scenario:numtest"]["status"], "failed")
        self.assertEqual(state["steps"]["scenario:extra"]["status"], "pending")
        self.assertFalse((run_dir / FOLDER).exists())
        resumed = run_project(self.project, resume_dir=run_dir, jobs=2, **self.options)
        self.assertEqual(resumed.status, "completed")
        self.assertTrue(resumed.steps["baseline"].resumed_from_checkpoint)
        self.assertEqual(list(resumed.scenario_gdxs), ["numtest", "extra"])
        for scenario in resumed.scenario_gdxs:
            self.assertFalse(resumed.steps[f"scenario:{scenario}"].resumed_from_checkpoint)

    def test_parallel_matches_serial_scenarios_and_sensitivity(self) -> None:
        events = []
        serial_events = []
        options = dict(
            **self.options,
            scenarios=("numtest", "none"),
            sam_sensitivity=True,
            sensitivity_epsilon=0.05,
            sensitivity_perturbations=2,
        )
        serial = run_project(self.project, progress_callback=serial_events.append, **options)
        parallel = run_project(self.project, jobs=2, progress_callback=events.append, **options)
        self.assertEqual(
            [e.event for e in serial_events if e.event.startswith("sensitivity_")],
            ["sensitivity_started", "sensitivity_completed"],
        )
        self.assertEqual(
            [e.event for e in events if e.event.startswith("sensitivity_")],
            ["sensitivity_started", "sensitivity_draw_completed",
             "sensitivity_draw_completed", "sensitivity_completed"],
        )
        self.assertEqual([e.pct for e in events if e.event == "sensitivity_draw_completed"], [50.0, 100.0])
        self.assertEqual(list(parallel.steps), list(serial.steps))
        self.assertEqual(list(parallel.scenario_gdxs), ["numtest", "none"])
        self.assertEqual(
            [e.step for e in events if e.event == "step_completed"], list(serial.steps)
        )
        scenario_events = [e for e in events if e.step.startswith("scenario:")]
        self.assertEqual(scenario_events[0].pct, 50.0)
        self.assertEqual(scenario_events[-1].pct, 100.0)
        self.assertEqual([e.pct for e in scenario_events], sorted(e.pct for e in scenario_events))
        for name, parallel_gdx in parallel.scenario_gdxs.items():
            serial_gdx = serial.scenario_gdxs[name]
            self.assertEqual(
                _read_gdx_levels(parallel_gdx, "xp", "er", "rgdpmp"),
                _read_gdx_levels(serial_gdx, "xp", "er", "rgdpmp"),
            )
            self.assertTrue((parallel.run_dir / "workspace_scenarios" / name / "fromGuiToRun.gms").is_file())
        for step, record in serial.steps.items():
            # Solve summaries can include wall-clock durations.
            p_record = parallel.steps[step]
            self.assertEqual(record.status, p_record.status)
            self.assertEqual(record.max_residual, p_record.max_residual)
            self.assertEqual(record.total_solve_count, p_record.total_solve_count)
        self.assertIsNotNone(serial.sam_sensitivity)
        self.assertIsNotNone(parallel.sam_sensitivity)
        self.assertEqual(parallel.sam_sensitivity.to_dict(), serial.sam_sensitivity.to_dict())

    def test_jobs_option_and_validation(self) -> None:
        from opengams.cli import build_parser, main

        parser = build_parser()
        self.assertEqual(parser.parse_args(["manage", "run", "."]).jobs, 1)
        for flag in ("-j", "--jobs"):
            self.assertEqual(parser.parse_args(["manage", "run", ".", flag, "3"]).jobs, 3)
        self.assertTrue(parser.parse_args(["manage", "run", ".", "--j"]).json)  # accepted for --json before --jobs
        with mock.patch("opengams.manage.runner.run_project", side_effect=RunnerError("stop")) as run:
            with mock.patch("sys.stderr"):
                main(["manage", "run", str(self.project), "-j", "3"])
        self.assertEqual(run.call_args.kwargs["jobs"], 3)
        with self.assertRaisesRegex(RunnerError, "positive integer"):
            run_project(self.project, jobs=0, **self.options)
        self.assertFalse((self.project / "runs").exists())


class TestResumeCheckpointing(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.proj = _build_synthetic_project(self.root)
        ensure_trusted(self.proj, pinned_commit="4de012a", model_dir=self.proj / "model", trust_model=True)

    def test_interrupted_run_resumes_skipping_completed_steps(self) -> None:
        executed_steps_first: list[str] = []
        from opengams.manage import runner as runner_mod

        real_exec = runner_mod._execute_step

        def crash_on_numtest(**kwargs: Any) -> Any:
            executed_steps_first.append(kwargs["step_name"])
            if kwargs["step_name"] == "scenario:numtest":
                raise KeyboardInterrupt("Simulated Ctrl+C during scenario:numtest")
            return real_exec(**kwargs)

        with mock.patch.object(runner_mod, "_execute_step", side_effect=crash_on_numtest):
            with self.assertRaises(KeyboardInterrupt):
                run_project(
                    self.proj,
                    country="SYN",
                    to_year=2016,
                    scenarios=("none", "numtest"),
                    skip_preflight=True,
                )

        self.assertEqual(executed_steps_first, ["data", "baseline", "scenario:none", "scenario:numtest"])
        run_dirs = list((self.proj / "runs").iterdir())
        self.assertEqual(len(run_dirs), 1)
        interrupted_dir = run_dirs[0]

        state = json.loads((interrupted_dir / STATE_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(state["status"], "interrupted")
        self.assertEqual(state["steps"]["data"]["status"], "completed")
        self.assertEqual(state["steps"]["baseline"]["status"], "completed")
        self.assertEqual(state["steps"]["scenario:none"]["status"], "completed")
        self.assertEqual(state["steps"]["scenario:numtest"]["status"], "failed")
        self.assertTrue((interrupted_dir / PROVENANCE_FILENAME).is_file())

        # Now resume: ONLY scenario:numtest should execute!
        executed_steps_resume: list[str] = []
        resume_events: list[ProgressEvent] = []

        def spy_exec(**kwargs: Any) -> Any:
            executed_steps_resume.append(kwargs["step_name"])
            return real_exec(**kwargs)

        with mock.patch.object(runner_mod, "_execute_step", side_effect=spy_exec):
            resumed = run_project(
                self.proj,
                country="SYN",
                to_year=2016,
                scenarios=("none", "numtest"),
                resume_dir=interrupted_dir,
                progress_callback=resume_events.append,
                skip_preflight=True,
            )

        self.assertEqual(resumed.run_dir.resolve(), interrupted_dir.resolve())
        self.assertEqual(resumed.status, "completed")
        self.assertEqual(executed_steps_resume, ["scenario:numtest"])
        self.assertTrue(resumed.steps["data"].resumed_from_checkpoint)
        self.assertTrue(resumed.steps["baseline"].resumed_from_checkpoint)
        self.assertTrue(resumed.steps["scenario:none"].resumed_from_checkpoint)
        self.assertFalse(resumed.steps["scenario:numtest"].resumed_from_checkpoint)
        self.assertEqual(set(resumed.scenario_gdxs), {"none", "numtest"})
        self.assertTrue(resumed.baseline_gdx and resumed.baseline_gdx.is_file())
        self.assertEqual(len(list((self.proj / "runs").iterdir())), 1)

        skipped_events = [e.step for e in resume_events if e.event == "step_skipped"]
        self.assertEqual(skipped_events, ["data", "baseline", "scenario:none"])

    def test_resume_rejects_modified_model_manifest(self) -> None:
        from opengams.manage import runner as runner_mod

        real_exec = runner_mod._execute_step

        def crash_on_baseline(**kwargs: Any) -> Any:
            if kwargs["step_name"] == "baseline":
                raise RuntimeError("Simulated baseline failure")
            return real_exec(**kwargs)

        with mock.patch.object(runner_mod, "_execute_step", side_effect=crash_on_baseline):
            with self.assertRaises(RuntimeError):
                run_project(
                    self.proj,
                    country="SYN",
                    to_year=2016,
                    scenarios=("none",),
                    skip_preflight=True,
                )

        run_dir = next((self.proj / "runs").iterdir())
        # Tamper with model file and re-trust -> resume must still refuse mismatched manifest
        gms = self.proj / "model" / "run.gms"
        gms.write_text(gms.read_text(encoding="utf-8") + "\n* changed\n", encoding="utf-8")
        with self.assertRaisesRegex(RunnerError, "model manifest changed"):
            run_project(
                self.proj,
                country="SYN",
                to_year=2016,
                scenarios=("none",),
                resume_dir=run_dir,
                trust_model=True,
                skip_preflight=True,
            )


# ---------------------------------------------------------------------------
# 5. Provenance completeness tests
# ---------------------------------------------------------------------------


class TestProvenance(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.proj = _build_synthetic_project(self.root)

    def test_record_without_pending_summary(self) -> None:
        from opengams.manage import runner
        from opengams.lang.session import Runtime

        def without_hook(**kwargs):
            kwargs.pop("solve_callback")
            return Runtime(**kwargs)

        with mock.patch.object(runner, "Runtime", without_hook):
            result = run_project(self.proj, country="SYN", to_year=2015, scenarios=(),
                                 trust_model=True, skip_preflight=True)
        record, = result.steps["baseline"].solves
        self.assertEqual((record["step"], record["model_name"]), ("baseline", "cge"))

    def test_failed_annual_retry_gets_a_separate_ipopt_attempt(self) -> None:
        extra = """
            Variables amount(all_t), dummy; Equations target, obj;
            target.. sqr(amount('2015')) =e= 4;
            obj.. dummy =e= 0;
            Model probe /target, obj/;
            amount.l('2015') = 1;
            probe.iterlim = 0; solve probe using cns;
            probe.iterlim = 200; solve probe using dnlp maximizing dummy;
            solve probe using dnlp maximizing dummy;
        """
        with mock.patch(__name__ + ".SYNTHETIC_RUN_GMS", SYNTHETIC_RUN_GMS + extra):
            project = _build_synthetic_project(self.root / "retry")
        attempts = []

        def solve(problem, solver_name=None):
            if problem.model_name != "probe":
                return solve_problem(problem, solver_name=solver_name)
            attempts.append(problem)
            if len(attempts) <= 2:
                return SolveResult("ipopt", SolveStatus.ITERATION_INTERRUPT, ModelStatus.ERROR_UNKNOWN,
                                   iterations=problem.options["iterlim"], primal=[v.initial for v in problem.variables])
            return solve_problem(problem)

        with mock.patch("opengams.manage.runner.solve_problem", solve):
            run = run_project(project, country="SYN", to_year=2015, scenarios=(), trust_model=True, skip_preflight=True)
        self.assertEqual([p.options["iterlim"] for p in attempts], [0, 200, 50, 200])
        self.assertEqual(attempts[2].variables, attempts[1].variables)
        self.assertLess(attempts[2].options["reslim"], attempts[1].options["reslim"])
        self.assertEqual(attempts[2].options["ipopt_options"], {"gamma_phi": 0.9, "resto.gamma_phi": 1e-8})
        record = load_provenance(run.run_dir)["steps"]["baseline"]["solves"][-2]
        self.assertGreater(record["iterations"], 200)
        log = (run.run_dir / "logs/baseline.log").read_text(encoding="utf-8")
        self.assertIn(f"[baseline] probe (2015) {record['ipopt_retry']}", log)
        self.assertIn(record["ipopt_retry"], (run.run_dir / "summary.md").read_text(encoding="utf-8"))

    @unittest.skipUnless(IPOPTSolver().is_available(), "needs IPOPT")
    def test_annual_retry_in_the_records(self) -> None:
        """Both engines. No point meets the first two solves of the model, so the second gets another attempt."""
        extra = """
            Parameter level /-1/; Variables amount(all_t), dummy; Equations target, obj;
            target.. sqr(amount('2015')) =e= level;
            obj.. dummy =e= 0;
            Model probe /target, obj/;
            amount.l('2015') = 1; probe.iterlim = 200;
            solve probe using dnlp maximizing dummy;
            solve probe using dnlp maximizing dummy;
            level = 4; amount.l('2015') = 1;
            solve probe using dnlp maximizing dummy;
        """
        with mock.patch(__name__ + ".SYNTHETIC_RUN_GMS", SYNTHETIC_RUN_GMS + extra):
            project = _build_synthetic_project(self.root / "records")
        run = run_project(project, country="SYN", to_year=2015, scenarios=(), trust_model=True, skip_preflight=True)
        first, second, third = load_provenance(run.run_dir)["steps"]["baseline"]["solves"][-3:]
        self.assertEqual([r["is_optimal"] for r in (first, second, third)], [False, False, True])
        self.assertNotIn("ipopt_retry", first)
        self.assertNotIn("ipopt_retry", third)
        self.assertRegex(second["ipopt_retry"], r"^Additional IPOPT attempt used \d+ iterations \([A-Z_]+\)\.$")
        self.assertIn(f"[baseline] probe (2015) {second['ipopt_retry']}",
                      (run.run_dir / "logs/baseline.log").read_text(encoding="utf-8").splitlines())
        self.assertIn(second["ipopt_retry"], (run.run_dir / "summary.md").read_text(encoding="utf-8"))

    def test_one_fresh_summary_per_solve(self) -> None:
        from opengams.manage import provenance

        # Reuse the same names after changing a level, bound, parameter and equation.
        extra = """
            scalar shift /1/; variables inputLevel, cost; equations first, second;
            first.. cost =g= inputLevel.l + shift;
            second.. cost =g= inputLevel.l + shift + 1;
            model probe /first/, other /second/;
            solve probe using lp minimizing cost;
            inputLevel.l = 3;
            solve probe using lp minimizing cost;
            cost.lo = 5;
            solve probe using lp minimizing cost;
            shift = 4;
            solve probe using lp minimizing cost;
            solve other using lp minimizing cost;
        """
        with mock.patch(__name__ + ".SYNTHETIC_RUN_GMS", SYNTHETIC_RUN_GMS + extra):
            project = _build_synthetic_project(self.root / "changes")
        import gc
        import weakref

        checked = []
        compute = provenance.compute_max_residual

        def count(problem, primal):
            if problem.model_name == "other":
                gc.collect()
                self.assertIsNone(checked[-4](), "the first probe's equation graph is still retained")
            checked.append(weakref.ref(problem))
            return compute(problem, primal)

        with mock.patch.object(provenance, "compute_max_residual", count):
            result = run_project(project, country="SYN", to_year=2015, scenarios=(),
                                 trust_model=True, skip_preflight=True)
        records = result.steps["baseline"].solves
        self.assertEqual([s["objective_value"] for s in records[-5:]], [1, 4, 5, 7, 8])
        if not RUST:  # it reports its own residuals
            self.assertEqual(len(checked), sum(len(step.solves) for step in result.steps.values()))

    @unittest.skipUnless(importlib.util.find_spec("xlrd") and importlib.util.find_spec("openpyxl"), "needs Excel readers")
    def test_xls_sam_keeps_its_name_and_bytes(self):
        sam = Path(__file__).with_name("fixtures") / "trade1900.xls"
        result = run_project(self.proj, country="SYN", to_year=2017, scenarios=(), sam_path=sam,
                             trust_model=True, skip_preflight=True)
        work = result.run_dir / "workspace"
        self.assertEqual((work / "inputs" / sam.name).read_bytes(), sam.read_bytes())
        self.assertIn("$setglobal samFile inputs/trade1900.xls", (work / "fromGuiToRun.gms").read_text(encoding="utf-8"))

    def test_provenance_json_completeness_including_custom_sam_hash(self) -> None:
        custom_sam = self.root / "custom_syn_sam.gdx"
        custom_sam.write_bytes(b"GAMSGDX-SYNTHETIC-CUSTOM-SAM")
        expected_sam_hash = sha256_file(custom_sam)

        res = run_project(
            self.proj,
            country="SYN",
            to_year=2017,
            scenarios=("none",),
            sam_path=custom_sam,
            trust_model=True,
            skip_preflight=True,
        )

        self.assertIsNotNone(res.provenance_path)
        assert res.provenance_path is not None
        prov = load_provenance(res.run_dir)

        self.assertEqual(prov["schema_version"], "1.0")
        self.assertEqual(prov["run_id"], res.run_id)
        self.assertEqual(prov["opengams_version"], __version__)
        self.assertTrue(prov["python"]["version"])
        self.assertTrue(prov["platform"]["os"])
        self.assertTrue(prov["platform"]["arch"])
        self.assertIn("available", prov["ipopt"])
        self.assertIn("backend", prov["ipopt"])

        self.assertEqual(prov["project"]["pinned_commit"], "4de012a")
        self.assertEqual(
            prov["project"]["manifest_sha256"],
            compute_manifest_sha256(self.proj / "model"),
        )

        # Every input file hashed, including model .gms files and custom --sam
        inputs = prov["inputs"]
        self.assertIn("model/gtapSamV6.gms", inputs)
        self.assertIn("model/run.gms", inputs)
        self.assertIn("project.json", inputs)
        sam_entries = [v for v in inputs.values() if v["sha256"] == expected_sam_hash]
        self.assertEqual(len(sam_entries), 1)

        # Verify fromGuiToRun.gms received workspace-relative POSIX path (no absolute/backslash path)
        gui_text = (res.run_dir / "workspace" / "fromGuiToRun.gms").read_text(encoding="utf-8")
        self.assertIn("$setglobal samFile inputs/custom_syn_sam.gdx", gui_text)
        scen_gui = (res.run_dir / "workspace_scenarios" / "none" / "fromGuiToRun.gms").read_text(encoding="utf-8")
        self.assertIn("$setglobal samFile inputs/custom_syn_sam.gdx", scen_gui)
        self.assertTrue((res.run_dir / "workspace_scenarios" / "none" / "inputs" / "custom_syn_sam.gdx").is_file())
        self.assertEqual(prov["settings"]["sam_mode"], "model_samFile")

        # Resolved settings
        self.assertEqual(prov["settings"]["country"], "SYN")
        self.assertEqual(prov["settings"]["to_year"], 2017)
        self.assertEqual(prov["settings"]["optdir"], "opt")
        self.assertEqual(prov["settings"]["sam_tol"], DEFAULT_SAM_TOL)
        self.assertEqual(prov["settings"]["sam_constr_viol_tol"], DEFAULT_SAM_CONSTR_VIOL_TOL)
        self.assertTrue(prov["settings"]["sam_single_thread"])

        # Per-step timing, solver statuses, max residuals, year-solve counts
        for step_name in ("data", "baseline", "scenario:none"):
            s = prov["steps"][step_name]
            self.assertEqual(s["status"], "completed")
            self.assertGreaterEqual(s["wall_seconds"], 0.0)
            self.assertIsNotNone(s["max_residual"])
            self.assertLess(s["max_residual"], 1e-6)
            self.assertGreaterEqual(len(s["solves"]), 1)
        self.assertEqual(prov["steps"]["baseline"]["year_solve_count"], 3)
        self.assertEqual(prov["steps"]["scenario:none"]["year_solve_count"], 3)
        self.assertEqual(prov["totals"]["year_solve_count"], 6)
        self.assertTrue(prov["totals"]["all_steps_succeeded"])

        # Strict RFC 8259 JSON roundtrip (no NaN / Infinity)
        raw_text = (res.run_dir / PROVENANCE_FILENAME).read_text(encoding="utf-8")
        json.loads(raw_text, parse_constant=self._forbid_json_constant)

    @staticmethod
    def _forbid_json_constant(token: str) -> Any:
        raise AssertionError(f"Non-standard JSON constant found: {token}")


class TestStoppedRun(unittest.TestCase):
    solve = "Solve hpd using qcp minimizing z;"

    def project(self, data: str, *, after_aux: str = "") -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        aux = "Solve m_ghgInv using nlp minimizing ghg_obj;"
        run = SYNTHETIC_RUN_GMS.replace(aux, aux + "\n" + after_aux)
        with (mock.patch(__name__ + ".SYNTHETIC_DATA_GMS", data),
              mock.patch(__name__ + ".SYNTHETIC_RUN_GMS", run)):
            return _build_synthetic_project(Path(tmp.name), include_aux_fail=bool(after_aux))

    def failure(self, project: Path, step: str = "data") -> tuple[str, list[dict]]:
        with contextlib.redirect_stderr(io.StringIO()) as err:
            code = main(["manage", "run", str(project), "--country", "SYN", "--to", "2015",
                         "--scenarios", "none", "--trust-model", "--skip-preflight"])
        self.assertEqual(code, 2, err.getvalue())
        folder, = (project / "runs").iterdir()
        state = json.loads((folder / STATE_FILENAME).read_text())
        self.assertEqual(state["status"], "failed")
        message = state["error"]
        self.assertEqual(err.getvalue().count(message), 1)
        self.assertIn(message.replace("\n", "\n    "), (folder / "summary.md").read_text())
        self.assertIn(html.escape(message), (folder / "summary.html").read_text())
        self.assertIn(message, (folder / "logs" / f"{step}.log").read_text())
        app = ManageWebApp(project)
        self.assertEqual(app.get_run_summary(folder.name)[1]["summary"]["error"], message)
        self.assertEqual(app.get_run_status(folder.name)[1]["run"]["error"], message)
        solves = state["steps"][step]["solves"]
        self.assertEqual(load_provenance(folder)["steps"][step]["solves"], solves)
        return message, solves

    def test_unrelated_error_after_auxiliary_failure(self) -> None:
        for statement, reason in (('abort "Missing population data";', "Aborted: Missing population data"),
                                  ("scalar bad; bad = m_ghgInv.modelstat / (1 - 1);", "division by zero"),
                                  ("scalar bad; bad = 1 / 0;", "division by zero")):
            with self.subTest(statement=statement):
                message, (aux,) = self.failure(self.project(SYNTHETIC_DATA_GMS, after_aux=statement), "baseline")
                self.assertTrue(aux["auxiliary"])
                self.assertFalse(aux["has_feasible_solution"])
                self.assertRegex(message, rf"(?i)^EvaluationError \(run.gms, line [0-9]+\): {reason}.*$")

    def test_only_results_read_by_the_stopped_statement_count(self) -> None:
        check = "abort$(m_ghgInv.numinfes > 0) 'Check emissions';"
        message, _ = self.failure(self.project(SYNTHETIC_DATA_GMS, after_aux=check), "baseline")
        self.assertIn("Aborted: Check emissions\nSYN, step baseline, model m_ghginv.", message)
        data = SYNTHETIC_DATA_GMS.replace('abort$(hpd.modelstat > 2) "SAM balancing failed";',
                                          'scalar status; status = hpd.modelstat; abort "Missing <data>";')
        message, _ = self.failure(self.project(data.replace("tot_stb / 100.0", "tot_stb / 199.0")))
        self.assertTrue(message.endswith("Aborted: Missing <data>"))

    def test_if_guarded_abort_reports_the_failed_model(self) -> None:
        data = SYNTHETIC_DATA_GMS.replace("tot_stb / 100.0", "tot_stb / 199.0").replace(
            'abort$(hpd.modelstat > 2) "SAM balancing failed";', 'if(hpd.modelstat > 2, abort "SAM balancing failed";);')
        message, _ = self.failure(self.project(data))
        self.assertIn("Aborted: SAM balancing failed\nSYN, step data, model hpd.", message)

    def test_indices_are_not_reported_as_solve_years(self) -> None:
        data = """Set t /2015,2016/; Positive Variable investment(t); Variable cost;
            investment.fx('2015') = 5; investment.up('2016') = 10;
            Equations capital, obj;
            capital.. investment('2015') + investment('2016') =e= 20;
            obj.. cost =e= investment('2016');
            Model cge_invest /all/; solve cge_invest using lp minimizing cost;
            abort$(cge_invest.modelstat > 2) "2016 capital plan failed";"""
        message, (solve,) = self.failure(self.project(data))
        self.assertEqual(solve["year"], "2015")
        self.assertIn("Aborted: 2016 capital plan failed\nSYN, step data, model cge_invest.", message)

        data = """Set sector /2011/; Positive Variable x(sector); Variable cost;
            Equations required(sector), obj;
            required(sector).. x(sector) =e= -1;
            obj.. cost =e= sum(sector, x(sector));
            Model allocation /all/; solve allocation using lp minimizing cost;"""
        message, (solve,) = self.failure(self.project(data))
        self.assertEqual(solve["year"], "2011")
        self.assertIn("SYN, step data, model allocation.", message)

        data = """Set t /2015,2016/, active(t) /2015/; Scalar target /-1/;
            Positive Variable x(t); Variable cost; Equations required(t), obj;
            required(t)$active(t).. x(t) =e= target;
            obj.. cost =e= sum(active, x(active));
            Model allocation /all/; solve allocation using lp minimizing cost;
            target = 1; solve allocation using lp minimizing cost;
            active('2015') = no; active('2016') = yes;
            target = -1; solve allocation using lp minimizing cost;"""
        message, solves = self.failure(self.project(data))
        self.assertEqual([(s["year"], s["has_feasible_solution"]) for s in solves],
                         [("2015", False), ("2015", True), ("2016", False)])
        self.assertIn("On the last solve of this model, the solver found no solution.", message)

    def test_background_solves_are_not_explained_one_by_one(self) -> None:
        source = """Set t /2015,2016/, active(t) /2015/; Parameter target(t) /2015 -1, 2016 1/, h(t); Scalar got;
            Positive Variable x(t); Variable cost; Equations required(t), obj;
            required(t)$active(t).. x(t) =e= target(t); obj.. cost =e= sum(active, x(active));
            Model allocation /all/; allocation.solveLink = 6; option threadsAsync = 1;
            loop(t, active(active) = no; active(t) = yes;
                solve allocation using lp minimizing cost; h(t) = allocation.handle; got = readyCollect(allocation.handle););
            """
        both = "got = handleCollect(h('2016')); got = handleCollect(h('2015'));"
        for collect in (both, both + "abort$(allocation.modelstat > 2) 'Check';", "got = handleCollect(h('2015'));"):
            with self.subTest(collect=collect):
                message, _ = self.failure(self.project(source + collect))
                self.assertTrue(message.endswith("SAM from the model data.\nAt least one solve of this model failed."), message)

    def test_limits_of_a_program(self) -> None:
        for option, text in (("resLim", "time limit"), ("iterlim", "iteration limit")):
            data = (f"Variables x, cost; Equation obj; obj.. cost =e= exp(x) - 2*x; Model hpd /obj/; hpd.{option} = 0; "
                    "Solve hpd using nlp minimizing cost; abort$(hpd.modelstat > 2) 'Check';")
            with self.subTest(option):
                message, _ = self.failure(self.project(data))
                self.assertIn(f"The solver stopped at the {text}.", message)
                self.assertIn(f"raise {option}", message)

    def test_limit_options(self) -> None:
        for status, text, option in ((SolveStatus.RESOURCE_INTERRUPT, "time limit", "resLim"),
                                     (SolveStatus.ITERATION_INTERRUPT, "iteration limit", "iterlim")):
            result = SolveResult("test", status, ModelStatus.ERROR_UNKNOWN)
            with self.subTest(status=status), mock.patch("opengams.manage.runner.solve_problem", return_value=result):
                message, _ = self.failure(self.project(SYNTHETIC_DATA_GMS))
                self.assertIn(f"The solver stopped at the {text}.", message)
                self.assertIn(f"raise {option}", message)
                self.assertNotIn("gap", message)

    def ipopt(self, data: str) -> Path:
        if not IPOPTSolver().is_available():
            self.skipTest("needs IPOPT")
        return self.project("option qcp=ipopt, nlp=ipopt;\n" + data)

    def test_different_total_does_not_repair_failed_solve(self) -> None:
        data = SYNTHETIC_DATA_GMS.replace(self.solve, f"""
            scalar saved; tot_stb = 199; {self.solve}
            saved = d_stb.l; tot_stb = 100; {self.solve}
        """).replace("sam_dom('stb') = d_stb.l;", "sam_dom('stb') = saved;")
        project = self.ipopt(data)
        message, (failed, solved) = self.failure(project)
        self.assertFalse(failed["has_feasible_solution"])
        self.assertTrue(solved["has_feasible_solution"])
        self.assertIn("bal_stb", message)
        self.assertIn("Another solve of this model succeeded later.", message)
        self.assertNotIn("earlier attempt", message)
        self.assertFalse(list((project / "runs").glob("*/outputs/baseline.gdx")))

    def test_small_gap_on_large_totals(self) -> None:
        data = SYNTHETIC_DATA_GMS.replace("99.0;", "1000000;").replace("=e= tot_stb;", "=e= 1000000;")
        data = data.replace("d_flt + e_flt =e= tot_flt;", "d_stb + e_stb =e= 1000000.0001;")
        message, (solve,) = self.failure(self.ipopt(data))
        self.assertEqual(solve["primal_violations"], 2)
        self.assertAlmostEqual(solve["max_residual"], 5e-5, delta=1e-6)
        self.assertRegex(message, r"bal_(stb|flt).*0\.00005")

    def test_starting_point_changes_outcome(self) -> None:
        data = SYNTHETIC_DATA_GMS.replace("d_stb + e_stb =e= tot_stb", "sqr(d_stb - 4) =e= 16")
        data = data.replace("using qcp", "using nlp")
        message, (solve,) = self.failure(self.ipopt(data.replace("d_stb.l = 60.0", "d_stb.l = 1")))
        self.assertEqual(solve["model_status"], "LOCALLY_INFEASIBLE")
        self.assertIn("data or the starting point", message)
        good = self.ipopt(data.replace("d_stb.l = 60.0", "d_stb.l = 8"))
        result = run_project(good, country="SYN", to_year=2015, scenarios=(), trust_model=True, skip_preflight=True)
        self.assertAlmostEqual(result.steps["data"].max_residual, 0)

    def test_last_attempt_after_timeout(self) -> None:
        data = SYNTHETIC_DATA_GMS.replace(self.solve, f"""
            tot_stb = 199; hpd.reslim = 0.00001; {self.solve}
            hpd.reslim = 20; {self.solve}
        """)
        message, (first, last) = self.failure(self.ipopt(data))
        self.assertEqual(first["solve_status"], "RESOURCE_INTERRUPT")
        self.assertEqual(last["model_status"], "LOCALLY_INFEASIBLE")
        self.assertIn("Aborted: SAM balancing failed\n", message)
        self.assertIn("On the last solve of this model, the solver found no point", message)
        self.assertIn("bal_stb", message)
        self.assertIn("starting point", message)
        self.assertNotIn("resLim", message)

    def test_last_attempt_after_an_intervening_model(self) -> None:
        data = SYNTHETIC_DATA_GMS.replace(self.solve, f"""
            tot_stb = 199; hpd.reslim = 0.00001; {self.solve}
            hpd.reslim = 20; hpd.iterlim = 1; {self.solve}
            model estimate /bal_flt, obj_hpd/; solve estimate using qcp minimizing z;
            hpd.iterlim = 400; {self.solve}
        """).replace('abort$(hpd.modelstat > 2) "SAM balancing failed";', "")
        message, (first, second, estimate, last) = self.failure(self.ipopt(data))
        self.assertEqual(first["solve_status"], "RESOURCE_INTERRUPT")
        self.assertEqual(second["solve_status"], "ITERATION_INTERRUPT")
        self.assertTrue(estimate["has_feasible_solution"])
        self.assertEqual(last["model_status"], "LOCALLY_INFEASIBLE")
        self.assertIn("On the last solve of this model, the solver found no point", message)
        self.assertIn("bal_stb (1 in model units)", message)
        self.assertNotIn("iterlim", message)

    def test_too_few_degrees_of_freedom(self) -> None:
        data = SYNTHETIC_DATA_GMS.replace("Model hpd /", """Equations a,b,c;
            a.. d_stb =e= 60; b.. e_stb =e= 41; c.. d_flt =e= 5; Model hpd /a,b,c,""")
        message, (solve,) = self.failure(self.ipopt(data))
        self.assertEqual(solve["solve_status"], "CAPABILITY_PROBLEM")
        self.assertIn("more equations than free variables", message)
        self.assertNotIn("account", message)


# ---------------------------------------------------------------------------
# 6. Item 6 — Repeatable SAM balancing & flat-valley sensitivity tests
# ---------------------------------------------------------------------------


class TestSamBalancingAndSensitivity(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_sam_balancing_injects_tight_ipopt_tolerances_and_single_thread_env(self) -> None:
        proj = _build_synthetic_project(self.root)
        observed: list[dict[str, Any]] = []

        def spy_solve(problem: OptimizationProblem, solver_name: str | None = None) -> SolveResult:
            if problem.model_name == "hpd":
                observed.append(
                    {
                        "ipopt_options": dict(problem.options.get("ipopt_options") or {}),
                        "OMP_NUM_THREADS": os.environ.get("OMP_NUM_THREADS"),
                        "OPENBLAS_NUM_THREADS": os.environ.get("OPENBLAS_NUM_THREADS"),
                        "MKL_NUM_THREADS": os.environ.get("MKL_NUM_THREADS"),
                    }
                )
            return solve_problem(problem, solver_name=solver_name)

        prev_omp = os.environ.get("OMP_NUM_THREADS")
        os.environ["OMP_NUM_THREADS"] = "4"
        try:
            with mock.patch("opengams.manage.runner.solve_problem", side_effect=spy_solve):
                res = run_project(
                    proj,
                    country="SYN",
                    to_year=2016,
                    scenarios=(),
                    trust_model=True,
                    skip_preflight=True,
                )
            # Previous env var MUST be restored after run
            self.assertEqual(os.environ.get("OMP_NUM_THREADS"), "4")
        finally:
            if prev_omp is None:
                os.environ.pop("OMP_NUM_THREADS", None)
            else:
                os.environ["OMP_NUM_THREADS"] = prev_omp

        self.assertEqual(res.status, "completed")
        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0]["ipopt_options"]["tol"], DEFAULT_SAM_TOL)
        self.assertEqual(observed[0]["ipopt_options"]["constr_viol_tol"], DEFAULT_SAM_CONSTR_VIOL_TOL)
        self.assertEqual(observed[0]["OMP_NUM_THREADS"], "1")
        self.assertEqual(observed[0]["OPENBLAS_NUM_THREADS"], "1")
        self.assertEqual(observed[0]["MKL_NUM_THREADS"], "1")

    def test_sam_balancing_is_repeatable_across_runs(self) -> None:
        proj = _build_synthetic_project(self.root)
        r1 = run_project(proj, country="SYN", to_year=2016, scenarios=(), trust_model=True, skip_preflight=True)
        r2 = run_project(proj, country="SYN", to_year=2016, scenarios=(), trust_model=True, skip_preflight=True)
        assert r1.baseline_gdx and r2.baseline_gdx
        d1 = _read_gdx_levels(r1.baseline_gdx, "sam_dom", "xp", "rgdpmp")
        d2 = _read_gdx_levels(r2.baseline_gdx, "sam_dom", "xp", "rgdpmp")
        self.assertEqual(d1, d2)

    def test_sam_sensitivity_flags_flat_valley_sector_as_informational_finding(self) -> None:
        # Flat curvature on 'flt' (1e-4) vs steep curvature on 'stb' (2.0):
        # a tiny near-optimal perturbation shifts 'flt' > 5% while 'stb' stays < 2%.
        proj = _build_synthetic_project(self.root, flat_curv="1e-4")
        res = run_project(
            proj,
            country="SYN",
            to_year=2016,
            scenarios=("none",),
            trust_model=True,
            skip_preflight=True,
            sam_sensitivity=True,
            sensitivity_threshold=0.05,
            sensitivity_perturbations=3,
            sensitivity_epsilon=5e-2,
        )

        # Finding MUST be informational — never an error!
        self.assertEqual(res.status, "completed")
        self.assertIsNotNone(res.sam_sensitivity)
        sens = res.sam_sensitivity
        assert sens is not None
        self.assertEqual(sens.status, "advisory")
        self.assertEqual(sens.num_perturbations, 3)
        self.assertEqual(len(sens.perturbations), 3)
        self.assertTrue(all(p["solved"] and p["balanced_feasible"] for p in sens.perturbations))

        flagged_names = [f.sector for f in sens.flagged_sectors]
        self.assertIn("flt", flagged_names)
        self.assertNotIn("stb", flagged_names)
        flt_finding = next(f for f in sens.flagged_sectors if f.sector == "flt")
        self.assertEqual(flt_finding.severity, "info")
        self.assertGreater(flt_finding.max_rel_shift, 0.05)
        self.assertIn("data-flatness", flt_finding.finding.lower())

        # Deterministic repeatability of sensitivity report
        assert res.baseline_gdx is not None
        sens_repeat = run_sam_sensitivity(
            proj,
            res.run_dir,
            baseline_gdx=res.baseline_gdx,
            country="SYN",
            to_year=2016,
            num_perturbations=3,
            epsilon=5e-2,
            threshold=0.05,
        )
        self.assertEqual(sens_repeat.sector_shifts, sens.sector_shifts)
        self.assertEqual([f.sector for f in sens_repeat.flagged_sectors], flagged_names)

        # Provenance includes sam_sensitivity summary
        prov = load_provenance(res.run_dir)
        self.assertIn("sam_sensitivity", prov)
        self.assertTrue(prov["sam_sensitivity"]["informational"])

    def test_rejected_tilts_do_not_count_as_completed_perturbations(self) -> None:
        proj = _build_synthetic_project(self.root, flat_curv="2.0")
        res = run_project(proj, country="SYN", to_year=2016, scenarios=(), trust_model=True, skip_preflight=True)
        with mock.patch("opengams.manage.runner._evaluate_original_objective", return_value=None):
            report = run_sam_sensitivity(proj, res.run_dir, baseline_gdx=res.baseline_gdx,
                                         country="SYN", to_year=2016, num_perturbations=1)
        self.assertEqual(report.status, "failed")
        self.assertFalse(report.perturbations[0]["solved"])

    def test_sam_sensitivity_reports_ok_when_no_flat_valley(self) -> None:
        # Steep curvature on BOTH sectors -> neither shifts > 5%
        proj = _build_synthetic_project(self.root, flat_curv="2.0")
        res = run_project(
            proj,
            country="SYN",
            to_year=2016,
            scenarios=(),
            trust_model=True,
            skip_preflight=True,
            sam_sensitivity=True,
            sensitivity_threshold=0.05,
            sensitivity_perturbations=2,
            sensitivity_epsilon=1e-3,
        )
        self.assertEqual(res.status, "completed")
        assert res.sam_sensitivity is not None
        self.assertEqual(res.sam_sensitivity.status, "ok")
        self.assertEqual(res.sam_sensitivity.flagged_sectors, [])
        self.assertLess(max(res.sam_sensitivity.sector_shifts.values()), 0.01)

    def test_resume_detects_planted_inc_inside_sav_output_dir(self) -> None:
        from opengams.manage.runner import _compute_workspace_manifest_sha256

        run_dir = self.root / "run_sav_check"
        ws = run_dir / "workspace"
        (ws / "sav").mkdir(parents=True)
        (ws / "run.gms").write_text("Scalar x / 1 /;\n", encoding="utf-8")
        (ws / "sav" / "data.gdx").write_bytes(b"binary-output")
        before = _compute_workspace_manifest_sha256(run_dir)
        # Updating binary output inside sav/ does not alter code hash
        (ws / "sav" / "data.gdx").write_bytes(b"binary-output-2")
        self.assertEqual(_compute_workspace_manifest_sha256(run_dir), before)
        # Planting an .inc or .gms inside sav/ MUST change the hash so --resume catches it
        (ws / "sav" / "gen.inc").write_text("$call echo tampered\n", encoding="utf-8")
        self.assertNotEqual(_compute_workspace_manifest_sha256(run_dir), before)


if __name__ == "__main__":
    unittest.main()
