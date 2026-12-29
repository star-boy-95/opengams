"""Run with -I in a clean environment, after installing both wheels."""

import json
import os
import sys
import zipfile
from pathlib import Path

import opengams
import opengams_fast
from opengams.errors import NotSupportedError, OpenGAMSError
from opengams.models import MODELS_DIR

ROOT = Path(__file__).resolve().parents[1]
for package in (opengams, opengams_fast):
    assert Path(package.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()), package.__file__
    assert package.__version__ == opengams.__version__
assert opengams_fast.HAS_HIGHS
assert opengams_fast.HAS_MPFR == (sys.platform != "win32")
wheel, = (ROOT / "dist").glob("opengams_fast-*.whl")
assert f"-cp310-abi3-{sys.argv[1]}" in wheel.name, wheel
with zipfile.ZipFile(wheel) as archive:
    assert any(p.endswith(".dist-info/licenses/THIRD_PARTY_LICENSES") for p in archive.namelist())
print(wheel.name, wheel.stat().st_size, "bytes", flush=True)

# Load the generator and comparator only after both installed modules.
sys.path.insert(0, str(ROOT / "crates/parity"))
from random_models import program
from reference import solve, state
from run import diff


def observe(source, backend):
    os.environ["OPENGAMS_BACKEND"] = backend
    try:
        ctx = opengams.run_gams(source, allow_file_io=False)
    except NotSupportedError:
        raise
    except OpenGAMSError as exc:
        return {"error": str(exc)}
    opengams.generate_listing(ctx)
    return json.loads(json.dumps({"state": state(ctx), "solves": [solve(s) for s in ctx.solves]}))


def compare(name, source, library=False):
    expected = observe(source, "python")
    if library:
        assert expected["solves"][0]["model_status"] in (1, 2), name
    try:
        actual = observe(source, "rust")
    except NotSupportedError as exc:
        if sys.platform != "win32" or name not in ("portfolio", "cobb_douglas") or "IPOPT unavailable" not in str(exc):
            raise
        print(name, "declined without the native IPOPT adapter")
        actual = observe(source, "auto")
    why = diff(expected, actual, bool(expected.get("solves")))
    assert not why, (name, why)
    print(name, "matched")


models = sorted(MODELS_DIR.glob("*.gms"))
assert len(models) == 7
for model in models:
    compare(model.stem, model.read_text(encoding="utf-8"), True)
for seed in (1, 2, 3, 4, 8, 14, 15, 18, 19, 20, 21, 22):
    compare(str(seed), program(seed))
