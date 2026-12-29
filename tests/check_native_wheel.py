"""Run with -I in a clean environment, after installing both wheels."""

import json
import os
import sys
import tempfile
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
    assert any(
        p.endswith(".dist-info/licenses/THIRD_PARTY_LICENSES")
        for p in archive.namelist()
    )
print(wheel.name, wheel.stat().st_size, "bytes", flush=True)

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
        ("before", "\nexecute 'echo once >> trace.txt';"),
        ("during", "\nexecseed=1e21;"),
    ):
        source = model + suffix
        expected, files = staged(source, "python")
        with (
            patch.object(_backend, "invoke", wraps=_backend.invoke) as attempt,
            patch.object(_backend, "fallback", wraps=_backend.fallback) as fallback,
        ):
            actual, outputs = staged(source, "auto")
        observed = (
            "before"
            if not attempt.called
            else "during"
            if fallback.called
            else "native"
        )
        # Seed 4 raises division by zero before reaching the late probe.
        # A real native error must win and must never trigger a retry.
        if seed == 4 and route == "during":
            assert "Division by zero" in expected["error"]
            route = "native"
        assert observed == route, (seed, route, observed)
        assert files == outputs, (seed, files, outputs)
        why = diff(expected, actual, bool(expected.get("solves")))
        assert not why, (seed, observed, why)
        counts[observed] += 1
print("Auto parity models with I/O probes", dict(counts))
