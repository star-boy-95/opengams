"""Record source jobs during unittest discovery in a disposable git archive.

Only inputs are recorded. We run a fresh, unpatched interpreter for the oracle,
so a test's stubs, artificial solver callbacks and assertions cannot serve as
reference results. Use the same pin as the selected reference, but a separate
copy as the working directory. No sources or fixtures belong in the repository.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import sys
import tempfile
import unittest
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from reference_pin import identify, selected


def inputs(runtime, source):
    opts = {
        "solver": runtime.forced_solver,
        "check_only": runtime.check_only,
        "allow_file_io": runtime.allow_file_io,
        "allow_exec": runtime.allow_exec,
        "gams_args": runtime.gams_args,
        "param_overrides": runtime.param_overrides,
        "filename": runtime.filename,
    }
    if math.isfinite(runtime.max_passes):
        opts["max_passes"] = int(runtime.max_passes)
    files = {}
    base = Path(runtime.base_dir).resolve()
    tmp = Path(tempfile.gettempdir()).resolve()
    if tmp in base.parents and base.is_dir() and not (base / "opengams").is_dir():
        # Keep test inputs, including deliberately damaged binary files.
        for path in sorted(base.rglob("*")):
            if (
                path.is_file()
                and not path.is_symlink()
                and base in path.resolve().parents
            ):
                if path.stat().st_size > 8_000_000 or len(files) >= 100:
                    raise ValueError("fixture too large")
                files[str(path.relative_to(base))] = base64.b64encode(
                    path.read_bytes()
                ).decode()
    if runtime.param_overrides:
        # A text key may contain dots. The interpreter, not capture,
        # decides which dots separate the dimensions of its domain.
        opts["param_overrides"] = {
            k: [
                [list(key) if isinstance(key, tuple) else key, v]
                for key, v in vals.items()
            ]
            if isinstance(vals, dict)
            else vals
            for k, vals in runtime.param_overrides.items()
        }
    case = {"source": source, "options": opts, "files": files}
    return json.dumps(case, sort_keys=True, allow_nan=False, default=os.fspath)


def main():
    reference = selected()
    if Path.cwd() == reference.root:
        raise ValueError("Run discovery in a separate disposable git archive")
    GAMSRuntime = identify(Path.cwd(), reference.commit).load().GAMSRuntime
    out = Path(sys.argv[1]).absolute()
    out.mkdir(parents=True, exist_ok=True)
    original = GAMSRuntime.run_source
    test = ""
    seen = set()

    class Result(unittest.TextTestResult):
        def startTest(self, current):
            nonlocal test
            test = current.id()
            super().startTest(current)

    def record(self, source, *args, **kwargs):
        if isinstance(source, str):
            try:
                payload = inputs(self, source)
            except (TypeError, ValueError, OSError) as exc:
                payload = json.dumps(
                    {"source": source, "unavailable": type(exc).__name__}
                )
            key = hashlib.sha256(payload.encode()).hexdigest()
            if key not in seen:
                seen.add(key)
                (out / f"{key}.json").write_text(
                    json.dumps(dict(test=test, **json.loads(payload)))
                )
        return original(self, source, *args, **kwargs)

    GAMSRuntime.run_source = record
    suite = unittest.defaultTestLoader.discover("tests")
    result = unittest.TextTestRunner(resultclass=Result).run(suite)
    print(f"Recorded {len(seen)} distinct jobs from {result.testsRun} tests")
    return int(not result.wasSuccessful())


if __name__ == "__main__":
    sys.exit(main())
