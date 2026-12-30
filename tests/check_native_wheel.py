"""Run with -I in a clean environment, after installing both wheels."""

import email
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import zipfile
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import opengams_fast

import opengams
from opengams import _backend
from opengams.errors import NotSupportedError, OpenGAMSError
from opengams.models import MODELS_DIR

ROOT = Path(__file__).resolve().parents[1]
for package in (opengams, opengams_fast):
    assert (
        Path(package.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
    ), package.__file__
    assert package.__version__ == opengams.__version__
assert opengams_fast.HAS_HIGHS
# Import runs all 33 operations in both directions plus decimal conversion.
assert opengams_fast.HAS_MPFR
libs = Path(opengams_fast.__file__).parent / "_libs"
for prefix in ("libgmp", "libmpfr", "COPYING.LESSER", "COPYING"):
    assert any(libs.glob(prefix + "*")), prefix
if sys.platform == "win32":
    for dll in ("libwinpthread-1.dll", "libgcc_s_seh-1.dll"):
        assert (libs / dll).is_file()
(wheel,) = (ROOT / "dist").glob("opengams_fast-*.whl")
assert f"-cp310-abi3-{sys.argv[1]}" in wheel.name, wheel
with zipfile.ZipFile(wheel) as archive:
    (metadata,) = [p for p in archive.namelist() if p.endswith(".dist-info/METADATA")]
    fields = email.message_from_bytes(archive.read(metadata))
    expression = "MIT AND ISC AND Zlib AND LGPL-3.0-or-later AND Apache-2.0 AND BSD-3-Clause"
    if sys.platform == "win32":
        expression += " AND (GPL-3.0-or-later WITH GCC-exception-3.1)"
    assert fields["License-Expression"] == expression
    assert fields.get_all("Requires-Dist") == [f"opengams=={opengams.__version__}"]
    folder = metadata.removesuffix("METADATA") + "licenses/"
    texts = {Path(p).name: archive.read(folder + p) for p in fields.get_all("License-File")}
    for name in ("LICENSE", "THIRD_PARTY_LICENSES", "GCC-EXCEPTION.txt", "winpthreads.txt", "Apache-2.0.txt"):
        assert texts[name]
    for name in ("COPYING", "COPYING.LESSER"):
        assert texts[name] == (libs / name).read_bytes()
    for crate in (b"cfg-if", b"portable-atomic", b"windows-link", b"Clarabel", b"Timothy A. Davis"):
        assert crate in texts["THIRD_PARTY_LICENSES"]
print(wheel.name, wheel.stat().st_size, "bytes", flush=True)

# An unusable bundle must never silently use the host MPFR. Use a fresh
# interpreter so neither the extension nor its resolved symbols are cached.
with tempfile.TemporaryDirectory() as folder:
    shutil.copytree(
        libs.parent, Path(folder, "opengams_fast"),
        ignore=shutil.ignore_patterns("libmpfr*"),
    )
    probe = subprocess.run(
        [
            sys.executable, "-I", "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); import opengams; "
            "assert opengams.run_gams('scalar x /9/;').params['x'].get(()) == 9",
            folder,
        ],
        env={**os.environ, "OPENGAMS_BACKEND": "auto"},
        capture_output=True, check=True, text=True,
    )
    assert "using Python" in probe.stderr and "MPFR" in probe.stderr, probe.stderr


def minimal_installation():
    """Only the two packages: no IPOPT, highspy, SciPy or NumPy."""
    script = """
import importlib.util, os, sys
import opengams
from opengams.models import MODELS_DIR
for name in ("highspy", "scipy", "numpy", "opengams_ipopt", "cyipopt"):
    assert importlib.util.find_spec(name) is None, name
def run(source, mode, **options):
    os.environ["OPENGAMS_BACKEND"] = mode
    ctx = opengams.run_gams(source, **options)
    opengams.generate_listing(ctx)
    return [(s.result.model_status, s.result.objective_value) for s in ctx.solves], ctx
for model in sorted(MODELS_DIR.glob("*.gms")):
    source = model.read_text(encoding="utf-8")
    (python, _), (auto, _) = (run(source, mode) for mode in ("python", "auto"))
    for (status, value), (other, found) in zip(python, auto, strict=True):
        assert status == other and abs(value - found) <= 1e-6 * max(1, abs(value)), (model.stem, python, auto)
lp = "variable z; equation e; e.. z=g=3; model m/all/; solve m using lp min z;"
for solver in (None, "highs", "scipy"):
    result = run(lp, "rust", solver=solver)[1].solves[0].result
    assert (result.solver_name, result.objective_value) == ("highs", 3) and result.message
from opengams.cli import main
assert main(["solvers"]) == 0
nonlinear = "variable z; binary variable x; equation e; e.. z=e=sqr(x-2)+1; model m/all/; solve m using %s min z;"
for kind in ("rmiqcp", "minlp"):  # the engine's own search does without IPOPT
    ((python, _),), ((status, value),) = (run(nonlinear % kind, mode)[0] for mode in ("python", "rust"))
    assert status == python and abs(value - 2) < 1e-6, (kind, python, status, value)
qcp = "variables x, z; equation e; e.. z=e=sqr(x-2)+1; model m/all/; solve m using qcp min z;"
result = run(qcp, "rust", solver="clarabel")[1].solves[0].result
assert (result.solver_name, result.model_status) == ("clarabel", 2) and abs(result.objective_value - 1) < 1e-6, result
"""
    with tempfile.TemporaryDirectory() as folder:
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", folder], check=True)
        python = Path(folder, *(("Scripts", "python.exe") if os.name == "nt" else ("bin", "python")))
        site = subprocess.run(
            [python, "-c", "import sysconfig; print(sysconfig.get_path('platlib'))"],
            capture_output=True, check=True, text=True,
        ).stdout.strip()
        for package in (opengams, opengams_fast):
            source = Path(package.__file__).parent
            shutil.copytree(source, Path(site, source.name), ignore=shutil.ignore_patterns("__pycache__"))
        done = subprocess.run([python, "-I", "-c", script], capture_output=True, check=False, text=True)
        assert done.returncode == 0, done.stdout + done.stderr
        print(done.stdout, done.stderr, "Minimal installation passed", sep="\n", flush=True)


minimal_installation()


def measure_startup():
    from opengams import _native_client

    for label, mode in (("python", "python"), ("cold", "auto"), ("warm", "auto")):
        samples = []
        with patch.dict(os.environ, OPENGAMS_BACKEND=mode), patch.object(
            _backend, "fallback", side_effect=AssertionError
        ):
            for _ in range(41):
                if label == "cold":
                    _native_client.close()
                start = time.perf_counter_ns()
                ctx = opengams.run_gams("scalar x /2/; x=x+3; display x;")
                samples.append((time.perf_counter_ns() - start) / 1e6)
                assert ctx.params["x"].get(()) == 5
            if label in ("cold", "warm"):
                assert _native_client._idle is not None
            _native_client.close()
        samples = sorted(samples[1:])
        print(
            f"tiny {label} median {statistics.median(samples):.3f} ms "
            f"p95 {samples[37]:.3f} ms", flush=True,
        )


measure_startup()

# Load the generator and comparator only after both installed modules.
sys.path.insert(0, str(ROOT / "crates/parity"))
from observations import diff, solve, state
from random_models import program


def observe(source, backend, **options):
    os.environ["OPENGAMS_BACKEND"] = backend
    try:
        ctx = opengams.run_gams(source, **(options or {"allow_file_io": False}))
    except NotSupportedError:
        raise
    except OpenGAMSError as exc:
        return {"error": str(exc)}
    opengams.generate_listing(ctx)
    return json.loads(
        json.dumps({"state": state(ctx), "solves": [solve(s) for s in ctx.solves]})
    )


def compare(name, source, library=False):
    expected = observe(source, "python")
    if library:
        assert expected["solves"][0]["model_status"] in (1, 2), name
    actual = observe(source, "rust")
    if library:
        # The engines may confirm an optimum with a different number of runs.
        for result in (expected, actual):
            for model in result["state"]["models"].values():
                assert model["results"].pop("iterusd") is not None, name
    why = diff(expected, actual, bool(expected.get("solves")))
    assert not why, (name, why)
    print(name, "matched")


models = sorted(MODELS_DIR.glob("*.gms"))
assert len(models) == 7
for model in models:
    compare(model.stem, model.read_text(encoding="utf-8"), True)
for seed in (1, 2, 3, 4, 8, 14, 15, 18, 19, 20, 21, 22):
    compare(str(seed), program(seed))


# Use identical generated models with small, deterministic I/O probes. The
# late probe exceeds the engine integer range after the solve has completed.
def staged(source, backend):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        (root / "trace.txt").write_bytes(b"start ")
        result = observe(source, backend, base_dir=folder, allow_exec=True)
        return result, {p.name: p.read_bytes() for p in root.iterdir()}


counts = Counter()
for seed in (1, 2, 3, 4, 8, 14, 15, 18, 19, 20, 21, 22):
    model = "$echoN once >> trace.txt\n" + program(seed)
    for route, suffix in (
        ("native", ""),
        ("command", "\nexecute 'echo once >> trace.txt';"),
        ("restart", "\nexecseed=1e21;"),
    ):
        source = model + suffix
        expected, files = staged(source, "python")
        with patch.object(_backend, "fallback", wraps=_backend.fallback) as fallback:
            actual, outputs = staged(source, "auto")
        # Seed 4 raises division by zero before reaching the late probe.
        # A real native error must win and must never trigger a retry.
        assert fallback.called == (route == "restart" and seed != 4), (seed, route)
        assert files == outputs, (seed, files, outputs)
        why = diff(expected, actual, bool(expected.get("solves")))
        assert not why, (seed, route, why)
        counts[route] += 1
print("Auto parity models with I/O probes", dict(counts))
