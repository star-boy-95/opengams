#!/usr/bin/env python3
"""Run OpenGAMS over public, permissively licensed GAMS models or the built-in library.

Sweep mode (public corpus, failure ranking):
    python3 -I scripts/corpus_sweep.py --cache DIR [--json out.json] [--markdown out.md] [--only TEXT]

Solver comparison mode (built-in 7-model library or external public corpus):
    python3 -I scripts/corpus_sweep.py --compare-solvers --builtin [--json-out out.json] [--markdown-out out.md]
    python3 -I scripts/corpus_sweep.py --compare-solvers --cache-dir DIR [--json-out out.json] [--markdown-out out.md]

Baseline regression check:
    python3 -I scripts/corpus_sweep.py --compare-solvers --builtin --compare-baseline prev.json \
        --max-pass-drop 0 --max-slowdown-factor 2.0

In external corpus mode, models are downloaded at pinned commits into ``--cache`` / ``--cache-dir``
(strictly outside this repository) and unpacked into a temporary directory for every run. Nothing is
redistributed: only repository names, commits, solver metrics, and error counts are reported. Copies of
GAMS Model Library files, which are not covered by the licence of the repository they were copied to,
are recognised by their ``SEQ=`` title and left out. External commands stay disabled. Programs of one
folder, below which they may write, run one after another, so that the result does not depend on timing.
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import contextlib
import datetime
import json
import math
import os
import platform
import re
try:
    import resource
except ImportError:  # pragma: no cover - Windows
    resource = None  # type: ignore[assignment]
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# repository, commit, SPDX identifier of its LICENSE file (checked 2026-12-24)
CORPUS = [
    ("BTU-EnerEcon/EM.POWER-INVEST", "1db1b8c647a5f8fd61e84e8d337184375371fa47", "MIT"),
    ("GEG-ETHZ/ReEDS", "6bd3128796b51aa7453f59edbf981366f7f7a65f", "MIT"),
    ("H2020-newTRENDs/GEM-E3-Code", "a4d3ab66bdbe370e0aa42bafd399b051eaae7e63", "MIT"),
    ("JustusvLiebig/GAMS_Optimization", "67cc677830ad6044b0672fac50ddacfa804738d1", "Apache-2.0"),
    ("KUAtmos/AIMTechnology_core", "8b2b5204ae372875f16779e6e5fc5ad095ae970c", "Apache-2.0"),
    ("NicholasHRoy/Haikuv3_CarbonScore", "4a93804d5379b3c061d9c979210638c5e901d2a8", "MIT"),
    ("OSeMOSYS/OSeMOSYS_GAMS", "8f2f3207190bea4fca683ca97573b75c682039d9", "Apache-2.0"),
    ("SLUTorbjornJansson/batmodel", "4cb1ad9457b6bcfbf4de983a168d47f34342c5f0", "CC0-1.0"),
    ("SuCCESsIAM/CLASH", "7af390c54b5d5f997715992a1c69d04b587e2d54", "MIT"),
    ("SuCCESsIAM/SuCCESsIAM", "22a1c69432826c2b7e7e1e9fef31b481afbb1c2c", "MIT"),
    ("V1aGK/GAMS_Profit", "478b1c6083096cec2c8475b8173d71554a4abf5b", "MIT"),
    ("bleibowicz/urban_climate_mitigation", "9a45903f479cad7fd5b16decf7557489b4837762", "Apache-2.0"),
    ("cga203/BiBiCo_land", "41999e31910320a13bbc79d1045f511be394cb59", "Apache-2.0"),
    ("chauenstein/COALMOD-World_v2.0", "1582018a5c4efdc387c8c764247c552b56afa748", "MIT"),
    ("chrismuris/S-DICE", "2fd91db3f91d99e2cedcd971e6398aba0b2cc392", "MIT"),
    ("d2p-finance/cfmm-numopt", "b42e8629115e6570ea4c978686c3bb19173d5071", "MIT"),
    ("datejada/SCUC-using-LODF", "882eb1abbf88cdd7e2f9dc32395939a3e383e124", "MIT"),
    ("datejada/SIGASUS", "4aaf3616bcdb575eb6bea682b0b40d594c987a07", "MIT"),
    ("datejada/generation-expansion-planning-models", "5c3e6f65799b975f137108ce8806e5f9138528e6", "MIT"),
    ("demigod-ares/Microgrid-Basics-GAMS-codes", "346830d755504dc7cde0996c13aabfbad1d31083", "MIT"),
    ("diw-berlin/dieter_old", "9cb0aabf0c17fb0c9eea2f8b1d57cf10637c651a", "MIT"),
    ("ds2010/Covid-19", "4f38f3c98502a9b25102a27419af52e189dbc8de", "MIT"),
    ("dzeke/CEE-6410-Rosenberg", "fd4b6348834ee3ea3eea5803ea0ac90cacc52cff", "BSD-3-Clause"),
    ("epri-dev/US-REGEN", "5f0d2cca8d2eb2a9a20f3bf7c9b19394d75c9284", "BSD-3-Clause"),
    ("erezyerushalmi/Patent_Boxes_Tax_Credits", "cf0145d22fc1d8f2e5ccd95ef46727f8f07f898e", "MIT"),
    ("eunseong-park/mm2004-replication", "100bb59fc883a44695be630096801fb73402d18f", "MIT"),
    ("frkunz/GAMS_PTDF_PSDF_LODF", "dbb761e0cab415d1215dacb6fd274a87824c5595", "MIT"),
    ("frkunz/stELMOD", "31c8a59f2d78bd751eebd7f260df74ca65a7a9a4", "MIT"),
    ("highRES-model/highRES-GB", "edad1399cb533f6da7c9b1cec9a886e5dab358e1", "MIT"),
    ("iDesignRES/GGM", "fa28dfd549011a91c15af2e2d8fe4fbfae24197b", "MIT"),
    ("iiasa/gams_stub", "463a440ae3483ab241d7f1746ce38c086749f7fc", "BSD-3-Clause"),
    ("jhultman/opti", "10d25d0bb7023d685709f1283f90198f32a8e67e", "MIT"),
    ("kellinpelrine/VotingSim", "44b0b5e5f04f3897ef631a79efd4f0ddfe44c08b", "MIT"),
    ("lkarpavicius/Practice--vs-results-based-subsidies", "167fb2e38f772272cfd08d7778076a9c6da397c9", "MIT"),
    ("maranasgroup/Optimization_Methods_in_Metabolic_Networks", "f7577795b20ad9ea135108a7c4472da1785a446d", "MIT"),
    ("merrickj/jmee2016", "dcf767657302deae02b65a81e5d606d51d8667c8", "MIT"),
    ("niclasmattsson/PhDenergymodels", "58f0c08c20add806798f1c14cc33724fabdf6f81", "MIT"),
    ("paopis/REMES-EU", "51799c64c01bc971875d1dd838a32b1bddd17d2e", "Apache-2.0"),
    ("paopis/REMES-EU-MultiFutures", "13d46a1bdb93ef54980e51ce56e8881773ee79f5", "Apache-2.0"),
    ("paopis/REMES-PATTERN", "43d9d743eb351a0ddb6581a47ed74a6fd2cc5a23", "Apache-2.0"),
    ("ravulapreethi/Uncertainty_Optimization", "bf3223faff4cf6d83c220ab6b8aaa0e35d847eac", "MIT"),
    ("shreeyashn20/Japan-Environmentally-Extended-Input-Output-Model",
     "8bceb46b911fd3b23e6e92972bb98c9f60b858e6", "Apache-2.0"),
    ("sina-04/GAMS-Optimization-Portfolio", "8ebe1cade22a35fa40e0001cf7f5b1a70175dd13", "MIT"),
    ("tommytommytommy/electricity-models", "6d9d79257e9352e0bac407f54cd87da5d3e723e7", "MIT"),
    ("witch-team/witch-cdr", "be34a2ee8c9da070eabfc90e074630ed2e75b173", "Apache-2.0"),
    ("witch-team/witchmodel", "ae0804599f40c0f0bafbc4326e26a57a15008b09", "Apache-2.0"),
    ("xiejh23/Solving-DEA-Models-with-Sum-of-fractional-Objectives",
     "cbfe6fc60aaf963f50668ad491ca7b2fa00256ba", "Apache-2.0"),
]

KEEP = {".gms", ".inc", ".gdx", ".csv", ".dat", ".set", ".txt", ".prn", ".tab", ".tsv", ".par", ".opt", ".scn", ".sce"}
MAX_FILE = 500_000  # bytes; larger files are not downloaded
STAGES = ("preprocess", "parse", "run", "solve", "ok")
OUTCOMES = {"ok": "runs to the end", "solve": "is accepted; a solve or a later statement needs more time"}
_LIBRARY = re.compile(r"\bSEQ\s*=\s*\d+", re.IGNORECASE)
_INCLUDE = re.compile(r"\$+\s*(?:bat)?include\s+[\"']?([^\s\"';]+)", re.IGNORECASE)

# Canonical ordering for built-in and optional solver backends
KNOWN_SOLVER_ORDER = (
    "simplex",
    "bnb",
    "auglag",
    "mcp",
    "minlp",
    "highs",
    "scipy",
    "glpk",
    "scip",
    "clarabel",
    "ipopt",
    "bonmin",
)

# ModelStatus quality rank used for regression detection on passing runs
_STATUS_RANK: dict[str, int] = {
    "OPTIMAL": 3,
    "LOCALLY_OPTIMAL": 2,
    "SOLVED": 2,
    "INTEGER_SOLUTION": 1,
}

SCHEMA_VERSION = 1


def slug(repo: str, commit: str) -> str:
    return f"{repo.replace('/', '__')}@{commit[:10]}"


def git(folder: Path, *args: str, data: bytes = b"") -> bytes:
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run(
        ["git", "-C", str(folder), *args], input=data, stdout=subprocess.PIPE, check=True, env=env
    ).stdout


def _current_git_sha() -> str:
    try:
        return git(ROOT, "rev-parse", "--short", "HEAD").decode().strip()
    except Exception:
        return "unknown"


def fetch(cache: Path, repo: str, commit: str) -> Path:
    """The files of the pinned commit up to ``MAX_FILE``, as a bare git repository; downloaded once."""
    path = cache / f"{slug(repo, commit)}.git"
    if not path.exists():
        part = path.with_suffix(".part")
        part.mkdir(exist_ok=True)
        git(part, "init", "-q", "--bare")
        git(part, "fetch", "-q", "--depth=1", f"--filter=blob:limit={MAX_FILE}", f"https://github.com/{repo}", commit)
        part.rename(path)
    return path


def unpack(source: Path, commit: str, target: Path) -> None:
    """Write models and their data to ``target``; larger files count as missing."""
    target.mkdir()
    names: dict[bytes, list[Path]] = {}
    for entry in git(source, "ls-tree", "-r", "-z", commit).split(b"\0")[:-1]:
        info, _, name = entry.partition(b"\t")
        path = Path(os.fsdecode(name))
        mode, _, blob = info.split()
        if path.suffix.lower() in KEEP and mode != b"120000" and ".." not in path.parts:
            names.setdefault(blob, []).append(path)
    found = git(source, "cat-file", "--batch", data=b"\n".join(names) + b"\n") if names else b""
    at = 0
    for blob, paths in names.items():
        header, _, _ = found[at:at + 200].partition(b"\n")
        at += len(header) + 1
        if header.endswith(b"missing"):
            continue
        size = int(header.split()[-1])
        for path in paths:
            (target / path).parent.mkdir(parents=True, exist_ok=True)
            (target / path).write_bytes(found[at:at + size])
        at += size + 1


def main_files(folder: Path) -> tuple[list[Path], int]:
    """Programs that no other file includes, and how many Model Library copies were left out."""
    texts = {
        p: p.read_text(encoding="utf-8", errors="replace")
        for p in sorted(folder.rglob("*"))
        if p.suffix.lower() in (".gms", ".inc")
    }
    included = {Path(name.replace("\\", "/")).stem.lower() for text in texts.values() for name in _INCLUDE.findall(text)}
    programs = [p for p in texts if p.suffix.lower() == ".gms" and p.stem.lower() not in included]
    own = [p for p in programs if not _LIBRARY.search(texts[p][:2000])]
    return own, len(programs) - len(own)


def _finite_or_none(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _active_engine() -> dict[str, str]:
    """Return metadata describing the active OpenGAMS execution engine."""
    from opengams import __version__, _backend

    mode = _backend.choice()
    _, engine = _backend.select()
    setting = _backend.chosen()
    suffix = f" (OPENGAMS_BACKEND={mode})" if setting else ""
    if engine is not None:
        return {
            "backend": "rust",
            "mode": mode,
            "label": f"Rust {engine.__version__}{suffix}",
        }
    return {
        "backend": "python",
        "mode": mode,
        "label": f"Python {__version__}{suffix}",
    }


_PROC_VMHWM_RE = re.compile(r"^VmHWM:\s+(\d+)\s+kB\b", re.MULTILINE)
_NATIVE_CHILD_PEAK_RSS_MB: float = 0.0


def _parse_proc_status_vmhwm_mb(status_text: str) -> Optional[float]:
    """Parse peak resident set size (MiB) from Linux ``/proc/<pid>/status`` text."""
    match = _PROC_VMHWM_RE.search(status_text)
    if match is None:
        return None
    kb = int(match.group(1))
    return round(kb / 1024.0, 2) if kb > 0 else None


def _read_proc_vmhwm_mb(pid: int | str = "self") -> Optional[float]:
    """Read Linux ``VmHWM`` (reset on ``execve``) for ``pid`` or ``'self'``."""
    try:
        text = Path(f"/proc/{pid}/status").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return _parse_proc_status_vmhwm_mb(text)


@contextlib.contextmanager
def _track_native_rss() -> Iterator[None]:
    """Scope Linux ``VmHWM`` tracking for out-of-process Rust workers and restore ``Worker.stop``."""
    global _NATIVE_CHILD_PEAK_RSS_MB
    _NATIVE_CHILD_PEAK_RSS_MB = 0.0
    if sys.platform != "linux":
        yield
        return
    try:
        from opengams import _native_client
    except Exception:
        yield
        return
    orig_stop = _native_client.Worker.stop

    def _recording_stop(self: Any) -> Any:
        global _NATIVE_CHILD_PEAK_RSS_MB
        proc = getattr(self, "proc", None)
        if proc is not None and getattr(proc, "pid", None):
            mb = _read_proc_vmhwm_mb(proc.pid)
            if mb is not None and mb > _NATIVE_CHILD_PEAK_RSS_MB:
                _NATIVE_CHILD_PEAK_RSS_MB = mb
        return orig_stop(self)

    _native_client.Worker.stop = _recording_stop
    try:
        yield
    finally:
        _native_client.Worker.stop = orig_stop


def _peak_rss_mb() -> Optional[float]:
    """Return peak resident set size (MiB) across this worker and any child engine process.

    On Linux, reads ``/proc/<pid>/status`` ``VmHWM`` (reset on ``execve``) instead of
    ``ru_maxrss``, which preserves the parent sweep driver's high-water mark across ``fork``+``exec``.
    """
    global _NATIVE_CHILD_PEAK_RSS_MB
    if sys.platform == "linux":
        native_client = sys.modules.get("opengams._native_client")
        if native_client is not None:
            with contextlib.suppress(Exception):
                idle = getattr(native_client, "_idle", None)
                proc = getattr(idle, "proc", None)
                if proc is not None and getattr(proc, "pid", None):
                    mb = _read_proc_vmhwm_mb(proc.pid)
                    if mb is not None and mb > _NATIVE_CHILD_PEAK_RSS_MB:
                        _NATIVE_CHILD_PEAK_RSS_MB = mb
                native_client.close()
        candidates = [
            v for v in (_read_proc_vmhwm_mb("self"), _NATIVE_CHILD_PEAK_RSS_MB or None)
            if v is not None
        ]
        return round(max(candidates), 2) if candidates else None

    if resource is None:
        return None
    native_client = sys.modules.get("opengams._native_client")
    if native_client is not None:
        with contextlib.suppress(Exception):
            native_client.close()
    self_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    child_rss = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    peak = max(self_rss, child_rss)
    if peak <= 0:
        return None
    divisor = 1024.0 * 1024.0 if sys.platform == "darwin" else 1024.0
    return round(peak / divisor, 2)


# ---------------------------------------------------------------------------
# One program, in a process of its own (standard sweep mode)
# ---------------------------------------------------------------------------


def check(path: str) -> dict[str, Any]:
    """How far one program gets. Parsing goes on after an error, to find every kind of syntax problem."""
    from opengams import run_gams
    from opengams.errors import OpenGAMSError
    from opengams.lang.lexer import preprocess_gams, tokenize
    from opengams.lang.parser import GAMSParser, _reject_unsupported

    with _track_native_rss():
        file = Path(path)
        source = file.read_text(encoding="utf-8", errors="replace")
        stage, errors = "preprocess", []
        try:
            pre = preprocess_gams(source, base_dir=str(file.parent), filename=file.name)
            stage = "parse"
            _reject_unsupported(pre)
            parser = GAMSParser(tokenize(pre), pre)
            while parser.peek_non_nl().kind != "EOF" and len(errors) < 50:
                start = parser.pos
                try:
                    if not parser.match("PUNCT", ";"):
                        parser.parse_statement()
                except OpenGAMSError as exc:
                    errors.append(str(exc))
                    parser.pos = max(parser.pos, start + 1)
                    while not (parser.peek().kind == "EOF" or parser.match("PUNCT", ";", skip_nl=False)):
                        parser.advance()
            if not errors:
                stage = "run"
                with contextlib.suppress(OpenGAMSError):  # without solutions, a program may well divide by zero
                    run_gams(source, base_dir=str(file.parent), filename=file.name, check_only=True)
                    print(json.dumps({"stage": "solve", "errors": ["time limit of the sweep"]}), flush=True)
                context = run_gams(source, base_dir=str(file.parent), filename=file.name)
                stage = "ok"
                return {
                    "stage": stage,
                    "errors": [],
                    "solves": [str(s.result.model_status) for s in context.solves],
                    "peak_rss_mb": _peak_rss_mb(),
                }
        except (OpenGAMSError, RecursionError) as exc:
            errors.append(str(exc) or type(exc).__name__)
        except Exception as exc:  # a crash of OpenGAMS is a finding, too
            errors.append(f"CRASH {type(exc).__name__}: {exc}")
        return {"stage": stage, "errors": errors, "peak_rss_mb": _peak_rss_mb()}


def _terminate_process_group(proc: subprocess.Popen[str]) -> None:
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except ProcessLookupError:
            return
        except OSError:
            pass
    with contextlib.suppress(OSError):
        proc.kill()


def _run_worker_subprocess(
    cmd: list[str],
    cwd: Path,
    limit: float,
) -> tuple[bool, int, str, str]:
    """Run a worker subprocess in its own session and kill its entire process group on timeout."""
    popen_kwargs: dict[str, Any] = {
        "cwd": cwd,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **popen_kwargs)
    try:
        stdout, stderr = proc.communicate(timeout=limit)
        return False, proc.returncode, stdout or "", stderr or ""
    except subprocess.TimeoutExpired as exc:
        _terminate_process_group(proc)
        try:
            stdout, stderr = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                proc.kill()
            stdout, stderr = proc.communicate()
        if not stdout and exc.stdout:
            stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else str(exc.stdout)
        if not stderr and exc.stderr:
            stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else str(exc.stderr)
        return True, proc.returncode if proc.returncode is not None else -9, stdout or "", stderr or ""
    except BaseException:
        _terminate_process_group(proc)
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            proc.wait(timeout=5)
        raise


def _copy_workspace_tree(src: Path, dst: Path, exclude_dir: Path) -> None:
    exclude_real = os.path.realpath(os.fspath(exclude_dir))

    def _ignore(dirpath: str, names: list[str]) -> set[str]:
        ignored: set[str] = set()
        for name in names:
            if name in (".git", "__pycache__") or name.endswith(".pyc"):
                ignored.add(name)
                continue
            full = os.path.join(dirpath, name)
            try:
                if os.path.realpath(full) == exclude_real:
                    ignored.add(name)
                    continue
                if os.path.islink(full) and not os.path.exists(full):
                    ignored.add(name)
                    continue
                st = os.stat(full)
                if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
                    ignored.add(name)
            except OSError:
                ignored.add(name)
        return ignored

    shutil.copytree(src, dst, ignore=_ignore, symlinks=False)


def _prepare_isolated_workspace(
    path: Path,
    tmp_dir: Path,
    workspace_root: Optional[Path] = None,
) -> Path:
    """Copy a model and its companion files into a fresh isolated directory for a single solver run."""
    work_dir = tmp_dir / "work"
    resolved_path = path.resolve()
    if workspace_root is not None:
        resolved_root = workspace_root.resolve()
        rel = resolved_path.relative_to(resolved_root)
        _copy_workspace_tree(resolved_root, work_dir, exclude_dir=tmp_dir)
        return work_dir / rel

    parent = resolved_path.parent
    if parent == Path(tempfile.gettempdir()).resolve():
        work_dir.mkdir(parents=True, exist_ok=True)
        dst = work_dir / resolved_path.name
        shutil.copy2(resolved_path, dst)
        return dst

    _copy_workspace_tree(parent, work_dir, exclude_dir=tmp_dir)
    return work_dir / resolved_path.name


def run_file(path: Path, limit: float) -> dict[str, Any]:
    timed_out, returncode, stdout, stderr = _run_worker_subprocess(
        [sys.executable, "-I", __file__, "--check", str(path)],
        cwd=path.parent,
        limit=limit,
    )
    lines = [line for line in stdout.splitlines() if line.strip()]
    if timed_out:
        if lines:
            with contextlib.suppress(json.JSONDecodeError):
                return json.loads(lines[-1])
        return {"stage": "run", "errors": ["time limit of the sweep"]}
    if returncode or not lines:
        return {"stage": "run", "errors": [f"CRASH exit code {returncode}: {stderr[-300:]}"]}
    return json.loads(lines[-1])


# ---------------------------------------------------------------------------
# Solver discovery, feasibility residual norm, and solver comparison mode
# ---------------------------------------------------------------------------


def discover_solvers(requested: Optional[Iterable[str]] = None) -> tuple[list[dict[str, Any]], list[str]]:
    """Discover registered built-in and optional backends in deterministic order.

    Returns ``(solvers_info, skipped_requested)`` where ``solvers_info`` lists every registered
    backend and ``skipped_requested`` lists any user-requested solvers that are unavailable or
    unregistered (never raising on unavailable optional backends).
    """
    from opengams import _backend

    _, raw = _backend.solvers()
    by_name: dict[str, dict[str, Any]] = {}
    for entry in raw:
        name = str(entry["name"]).lower()
        by_name[name] = {
            "name": name,
            "description": str(entry.get("description", "")),
            "available": bool(entry.get("available", False)),
            "builtin": bool(entry.get("builtin", False)),
            "supported_types": [str(pt).upper() for pt in entry.get("supported_types", [])],
        }

    ordered_names = [n for n in KNOWN_SOLVER_ORDER if n in by_name]
    ordered_names += sorted(n for n in by_name if n not in KNOWN_SOLVER_ORDER)
    solvers_info = [by_name[n] for n in ordered_names]

    skipped: list[str] = []
    if requested is not None:
        req_clean = [s.strip().lower() for s in requested if s.strip()]
        for name in req_clean:
            if name not in by_name or not by_name[name]["available"]:
                skipped.append(name)
        req_set = set(req_clean)
        for info in solvers_info:
            if info["name"] not in req_set:
                info["selected"] = False
            else:
                info["selected"] = info["available"]
    else:
        for info in solvers_info:
            info["selected"] = info["available"]

    return solvers_info, skipped


def compute_primal_max_violation(
    problem: Any,
    primal: list[float],
    feas_tol: float = 1e-5,
) -> tuple[bool, Optional[float], str]:
    """Verify primal feasibility and compute exact maximum bound/equation/integrality residual norm."""
    from opengams.errors import OpenGAMSError
    from opengams.ir import (
        DISCRETE_TYPES,
        NO_OBJECTIVE_TYPES,
        EqSense,
        VarType,
        row_violations,
        verify_primal_feasibility,
    )

    if not primal or len(primal) != problem.num_vars:
        return False, None, f"Primal vector length {len(primal)} != {problem.num_vars}"
    if not all(math.isfinite(val) for val in primal):
        return False, None, "Non-finite value in primal vector"

    discrete = problem.problem_type in DISCRETE_TYPES
    is_feas, gate_viol, gate_msg = verify_primal_feasibility(
        problem, primal, feas_tol=feas_tol, check_integrality=discrete
    )

    max_viol = gate_viol if math.isfinite(gate_viol) else 0.0

    if problem.problem_type in NO_OBJECTIVE_TYPES:
        viols = row_violations(problem, primal, tol=0.0)
        if viols is None:
            return False, None, gate_msg or "Equations cannot be evaluated at primal point"
        if viols:
            max_viol = max(max_viol, max(viols))
        return is_feas, _finite_or_none(max_viol), gate_msg

    for v in problem.variables:
        val = primal[v.col]
        if math.isfinite(v.lower):
            max_viol = max(max_viol, v.lower - val)
        if math.isfinite(v.upper):
            max_viol = max(max_viol, val - v.upper)
        if discrete and v.var_type in (VarType.BINARY, VarType.INTEGER):
            max_viol = max(max_viol, abs(val - round(val)))
            if v.var_type == VarType.BINARY:
                max_viol = max(max_viol, -val, val - 1.0)

    for eq in problem.equations:
        if eq.sense == EqSense.FREE:
            continue
        try:
            try:
                res, _ = eq.eval_residual(primal)
            except OpenGAMSError:
                if eq.nl_node is None:
                    raise
                res = eq.nl_node.value_at(primal)
        except Exception as exc:
            return False, None, f"Evaluation error in {eq.full_name}: {exc}"
        if not math.isfinite(res):
            return False, None, f"Non-finite residual in {eq.full_name}: {res}"
        if eq.sense == EqSense.EQ:
            viol = abs(res)
        elif eq.sense == EqSense.LE:
            viol = max(0.0, res)
        elif eq.sense == EqSense.GE:
            viol = max(0.0, -res)
        else:
            viol = 0.0
        if viol > max_viol:
            max_viol = viol

    return is_feas, _finite_or_none(max_viol), gate_msg


def _extract_solve_types(statements: Iterable[Any]) -> list[str]:
    """Collect distinct SolveStmt problem types (upper-case, in encounter order) from an AST."""
    from opengams.lang import ast_nodes as ast

    found: list[str] = []
    seen: set[str] = set()

    def walk(stmts: Iterable[Any]) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.SolveStmt):
                pt = stmt.problem_type.upper()
                if pt not in seen:
                    seen.add(pt)
                    found.append(pt)
            for attr in ("body", "then_body", "else_body", "statements"):
                child = getattr(stmt, attr, None)
                if isinstance(child, list):
                    walk(child)
            elif_branches = getattr(stmt, "elif_branches", None)
            if isinstance(elif_branches, list):
                for branch in elif_branches:
                    if isinstance(branch, tuple) and len(branch) >= 2 and isinstance(branch[1], list):
                        walk(branch[1])

    walk(statements)
    return found


def probe_problem_types(path: str) -> dict[str, Any]:
    """Parse a GAMS file without solving to discover its Solve statement problem types."""
    from opengams.errors import OpenGAMSError
    from opengams.lang.parser import parse_gams

    file = Path(path)
    source = file.read_text(encoding="utf-8", errors="replace")
    try:
        program = parse_gams(source, base_dir=str(file.parent), filename=file.name, allow_exec=False)
        return {"stage": "parsed", "problem_types": _extract_solve_types(program.statements), "error": None}
    except (OpenGAMSError, RecursionError) as exc:
        return {"stage": "parse", "problem_types": [], "error": str(exc) or type(exc).__name__}
    except Exception as exc:
        return {"stage": "parse", "problem_types": [], "error": f"CRASH {type(exc).__name__}: {exc}"}


def benchmark_source(
    source: str,
    solver_name: str,
    base_dir: str = ".",
    filename: Optional[str] = None,
) -> dict[str, Any]:
    """Execute a GAMS program forcing ``solver_name`` for compatible solves and collect metrics."""
    from opengams.errors import OpenGAMSError
    from opengams.ir import ModelStatus
    from opengams.lang.parser import parse_gams
    from opengams.lang.runtime import GAMSRuntime
    from opengams.solvers.registry import solve_problem

    with _track_native_rss():
        t0 = time.perf_counter()
        solvers_info, _ = discover_solvers([solver_name])
        solver_key = solver_name.strip().lower()
        solver_meta = next((s for s in solvers_info if s["name"] == solver_key), None)
        if solver_meta is None or not solver_meta["available"]:
            err_detail = (
                f"Unknown solver {solver_name!r}"
                if solver_meta is None
                else f"Solver {solver_name!r} is registered but not installed/available on this machine."
            )
            return {
                "solver": solver_name,
                "passed": False,
                "stage": "unavailable",
                "model_status": None,
                "model_status_code": None,
                "solve_status": None,
                "solve_status_code": None,
                "objective": None,
                "max_violation": None,
                "feasible": None,
                "seconds": round(time.perf_counter() - t0, 6),
                "peak_rss_mb": _peak_rss_mb(),
                "solve_time": 0.0,
                "iterations": 0,
                "error": err_detail,
                "solves": [],
            }

        supported_types = set(solver_meta["supported_types"])
        mixed_types = False
        with contextlib.suppress(Exception):
            program = parse_gams(source, base_dir=base_dir, filename=filename, allow_exec=False)
            ptypes = _extract_solve_types(program.statements)
            mixed_types = bool(ptypes) and any(pt not in supported_types for pt in ptypes)

        if mixed_types:
            def solve_cb(problem: Any, requested: Optional[str]) -> Any:
                target = solver_key if problem.problem_type.value.upper() in supported_types else requested
                return solve_problem(problem, solver_name=target)

            rt = GAMSRuntime(
                solve_callback=solve_cb,
                base_dir=base_dir,
                allow_file_io=True,
                allow_exec=False,
                filename=filename,
            )
        else:
            rt = GAMSRuntime(
                forced_solver=solver_key,
                base_dir=base_dir,
                allow_file_io=True,
                allow_exec=False,
                filename=filename,
            )
        try:
            ctx = rt.run_source(source)
        except (OpenGAMSError, RecursionError) as exc:
            return {
                "solver": solver_name,
                "passed": False,
                "stage": "run",
                "model_status": None,
                "model_status_code": None,
                "solve_status": None,
                "solve_status_code": None,
                "objective": None,
                "max_violation": None,
                "feasible": None,
                "seconds": round(time.perf_counter() - t0, 6),
                "peak_rss_mb": _peak_rss_mb(),
                "solve_time": 0.0,
                "iterations": 0,
                "error": str(exc) or type(exc).__name__,
                "solves": [],
            }
        except Exception as exc:
            return {
                "solver": solver_name,
                "passed": False,
                "stage": "run",
                "model_status": None,
                "model_status_code": None,
                "solve_status": None,
                "solve_status_code": None,
                "objective": None,
                "max_violation": None,
                "feasible": None,
                "seconds": round(time.perf_counter() - t0, 6),
                "peak_rss_mb": _peak_rss_mb(),
                "solve_time": 0.0,
                "iterations": 0,
                "error": f"CRASH {type(exc).__name__}: {exc}",
                "solves": [],
            }

        wall_seconds = round(time.perf_counter() - t0, 6)
        acceptable_statuses = {
            ModelStatus.OPTIMAL,
            ModelStatus.LOCALLY_OPTIMAL,
            ModelStatus.INTEGER_SOLUTION,
            ModelStatus.SOLVED,
        }

        solve_records: list[dict[str, Any]] = []
        all_passed = bool(ctx.solves)
        overall_max_viol: Optional[float] = 0.0 if ctx.solves else None
        all_feasible: Optional[bool] = True if ctx.solves else None

        for rec in ctx.solves:
            res = rec.result
            is_feas, max_viol, feas_msg = compute_primal_max_violation(rec.problem, res.primal)
            status_ok = res.model_status in acceptable_statuses
            solve_ok = status_ok and is_feas
            if not solve_ok:
                all_passed = False
            if not is_feas:
                all_feasible = False
            if max_viol is None:
                overall_max_viol = None
            elif overall_max_viol is not None:
                overall_max_viol = max(overall_max_viol, max_viol)

            solve_records.append({
                "model_name": rec.model_name,
                "problem_type": rec.problem.problem_type.value.upper(),
                "solver_used": res.solver_name,
                "passed": solve_ok,
                "model_status": res.model_status.name,
                "model_status_code": int(res.model_status.value),
                "solve_status": res.solve_status.name,
                "solve_status_code": int(res.solve_status.value),
                "objective": _finite_or_none(res.objective_value),
                "max_violation": max_viol,
                "feasible": is_feas,
                "feasibility_message": feas_msg or None,
                "solve_time": round(float(res.solve_time), 6),
                "iterations": int(res.iterations),
                "nodes": int(res.nodes),
                "message": res.message or None,
            })

        primary = solve_records[-1] if solve_records else None
        total_solve_time = round(sum(s["solve_time"] for s in solve_records), 6)
        total_iters = sum(s["iterations"] for s in solve_records)
        err_msg = None
        if not ctx.solves:
            err_msg = "Program completed without executing any Solve statement"
        elif not all_passed and primary is not None:
            err_msg = primary.get("feasibility_message") or primary.get("message") or primary["model_status"]

        return {
            "solver": solver_name,
            "passed": all_passed,
            "stage": "ok",
            "model_status": primary["model_status"] if primary else None,
            "model_status_code": primary["model_status_code"] if primary else None,
            "solve_status": primary["solve_status"] if primary else None,
            "solve_status_code": primary["solve_status_code"] if primary else None,
            "objective": primary["objective"] if primary else None,
            "max_violation": overall_max_viol,
            "feasible": all_feasible,
            "seconds": wall_seconds,
            "peak_rss_mb": _peak_rss_mb(),
            "solve_time": total_solve_time,
            "iterations": total_iters,
            "error": err_msg,
            "solves": solve_records,
        }


def _run_file_with_solver(
    path: Path,
    solver_name: str,
    limit: float,
    workspace_root: Optional[Path] = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="opengams-solver-run-") as tmp_dir:
        isolated_path = _prepare_isolated_workspace(path, Path(tmp_dir), workspace_root=workspace_root)
        timed_out, returncode, stdout, stderr = _run_worker_subprocess(
            [sys.executable, "-I", __file__, "--check-solver", str(isolated_path), "--worker-solver", solver_name],
            cwd=isolated_path.parent,
            limit=limit,
        )
    if timed_out:
        return {
            "solver": solver_name,
            "passed": False,
            "stage": "solve",
            "model_status": None,
            "model_status_code": None,
            "solve_status": "RESOURCE_INTERRUPT",
            "solve_status_code": 3,
            "objective": None,
            "max_violation": None,
            "feasible": None,
            "seconds": round(time.perf_counter() - t0, 6),
            "solve_time": 0.0,
            "iterations": 0,
            "error": "time limit of the sweep",
            "solves": [],
        }
    lines = [line for line in stdout.splitlines() if line.strip()]
    if returncode or not lines:
        return {
            "solver": solver_name,
            "passed": False,
            "stage": "run",
            "model_status": None,
            "model_status_code": None,
            "solve_status": None,
            "solve_status_code": None,
            "objective": None,
            "max_violation": None,
            "feasible": None,
            "seconds": round(time.perf_counter() - t0, 6),
            "solve_time": 0.0,
            "iterations": 0,
            "error": f"CRASH exit code {returncode}: {stderr[-300:]}",
            "solves": [],
        }
    return json.loads(lines[-1])


def _probe_file_subprocess(path: Path, limit: float) -> dict[str, Any]:
    timed_out, returncode, stdout, stderr = _run_worker_subprocess(
        [sys.executable, "-I", __file__, "--probe-types", str(path)],
        cwd=path.parent,
        limit=limit,
    )
    if timed_out:
        return {"stage": "parse", "problem_types": [], "error": "time limit of the sweep"}
    lines = [line for line in stdout.splitlines() if line.strip()]
    if returncode or not lines:
        return {"stage": "parse", "problem_types": [], "error": f"CRASH exit code {returncode}: {stderr[-200:]}"}
    return json.loads(lines[-1])


def compute_objective_agreement(
    results: dict[str, dict[str, Any]],
    obj_tol: float = 1e-4,
) -> dict[str, Any]:
    """Compute cross-solver objective agreement across all passing solvers with a finite objective."""
    passing = [
        (sname, float(entry["objective"]))
        for sname, entry in results.items()
        if entry.get("passed") and entry.get("objective") is not None and math.isfinite(float(entry["objective"]))
    ]
    if not passing:
        return {
            "status": "none",
            "solvers_compared": [],
            "min_objective": None,
            "max_objective": None,
            "max_diff": None,
            "rel_diff": None,
            "tolerance": obj_tol,
        }
    solvers_compared = [s for s, _ in passing]
    vals = [v for _, v in passing]
    lo, hi = min(vals), max(vals)
    diff = hi - lo
    scale = max(1.0, max(abs(v) for v in vals))
    rel = diff / scale
    if len(passing) == 1:
        status = "single"
    else:
        status = "agree" if diff <= obj_tol * scale else "mismatch"
    return {
        "status": status,
        "solvers_compared": solvers_compared,
        "min_objective": lo,
        "max_objective": hi,
        "max_diff": diff,
        "rel_diff": rel,
        "tolerance": obj_tol,
    }


def _summarize_comparison(
    scope: str,
    solvers_info: list[dict[str, Any]],
    skipped_solvers: list[str],
    models: list[dict[str, Any]],
    limit: float,
    obj_tol: float,
    skipped_library_copies: int = 0,
) -> dict[str, Any]:
    import opengams

    engine_info = _active_engine()
    by_solver: dict[str, dict[str, Any]] = {}
    all_rss: list[float] = []
    for info in solvers_info:
        if not info.get("selected"):
            continue
        sname = info["name"]
        runs = [m["results"][sname] for m in models if sname in m["results"]]
        attempted = len(runs)
        passed = sum(1 for r in runs if r.get("passed"))
        total_sec = round(sum(float(r.get("seconds", 0.0)) for r in runs), 6)
        viols = [float(r["max_violation"]) for r in runs if r.get("max_violation") is not None]
        rss_vals = [float(r["peak_rss_mb"]) for r in runs if r.get("peak_rss_mb") is not None]
        all_rss.extend(rss_vals)
        by_solver[sname] = {
            "builtin": info["builtin"],
            "supported_types": info["supported_types"],
            "attempted": attempted,
            "passed": passed,
            "failed": attempted - passed,
            "pass_rate": round(passed / attempted, 6) if attempted else None,
            "total_seconds": total_sec,
            "max_peak_rss_mb": round(max(rss_vals), 2) if rss_vals else None,
            "max_violation": max(viols) if viols else None,
        }

    total_runs = sum(s["attempted"] for s in by_solver.values())
    total_passed = sum(s["passed"] for s in by_solver.values())
    total_seconds = round(sum(s["total_seconds"] for s in by_solver.values()), 6)
    mismatches = sum(1 for m in models if m.get("agreement", {}).get("status") == "mismatch")

    return {
        "schema_version": SCHEMA_VERSION,
        "mode": "compare_solvers",
        "scope": scope,
        "opengams_version": opengams.__version__,
        "engine": engine_info["label"],
        "backend": engine_info["backend"],
        "backend_mode": engine_info["mode"],
        "python_version": platform.python_version(),
        "git_sha": _current_git_sha(),
        "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "limit_seconds": limit,
        "obj_tol": obj_tol,
        "skipped_library_copies": skipped_library_copies,
        "solvers": solvers_info,
        "available_solvers": [s["name"] for s in solvers_info if s["available"]],
        "selected_solvers": [s["name"] for s in solvers_info if s.get("selected")],
        "unavailable_solvers": [s["name"] for s in solvers_info if not s["available"]],
        "skipped_solvers": skipped_solvers,
        "models": models,
        "summary": {
            "total_models": len(models),
            "total_runs": total_runs,
            "total_passed": total_passed,
            "overall_pass_rate": round(total_passed / total_runs, 6) if total_runs else None,
            "total_seconds": total_seconds,
            "max_peak_rss_mb": round(max(all_rss), 2) if all_rss else None,
            "objective_mismatches": mismatches,
            "by_solver": by_solver,
        },
    }


def run_builtin_comparison(
    requested_solvers: Optional[Iterable[str]] = None,
    only: str = "",
    limit: float = 5.0,
    obj_tol: float = 1e-4,
) -> dict[str, Any]:
    """Compare all available compatible solvers across the built-in 7-model OpenGAMS library."""
    from opengams.models import MODELS_DIR, list_library_models

    solvers_info, skipped_solvers = discover_solvers(requested_solvers)
    selected_solvers = [s for s in solvers_info if s.get("selected")]

    needle = only.strip().lower()
    library_models = list_library_models()
    if needle:
        library_models = [
            m for m in library_models
            if needle in m["name"].lower()
            or needle in m["type"].lower()
            or needle in m["category"].lower()
            or needle in m["title"].lower()
        ]

    models_out: list[dict[str, Any]] = []
    for meta in library_models:
        name = meta["name"]
        ptype = meta["type"].upper()
        model_path = MODELS_DIR / f"{name}.gms"
        compat = [s["name"] for s in selected_solvers if ptype in s["supported_types"]]
        results: dict[str, dict[str, Any]] = {}
        for sname in compat:
            results[sname] = _run_file_with_solver(model_path, sname, limit)
        models_out.append({
            "id": name,
            "name": name,
            "title": meta["title"],
            "category": meta["category"],
            "problem_types": [ptype],
            "compatible_solvers": compat,
            "probe_error": None,
            "results": results,
            "agreement": compute_objective_agreement(results, obj_tol=obj_tol),
        })

    return _summarize_comparison(
        scope="builtin",
        solvers_info=solvers_info,
        skipped_solvers=skipped_solvers,
        models=models_out,
        limit=limit,
        obj_tol=obj_tol,
    )


def _compare_corpus_folder(
    repo: str,
    folder: Path,
    programs: list[Path],
    selected_solvers: list[dict[str, Any]],
    limit: float,
    obj_tol: float,
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for path in programs:
        rel_id = f"{repo}/{path.relative_to(folder)}"
        probe = _probe_file_subprocess(path, limit)
        ptypes: list[str] = probe.get("problem_types") or []
        compat = [
            s["name"] for s in selected_solvers
            if any(pt in s["supported_types"] for pt in ptypes)
        ] if ptypes else []
        results: dict[str, dict[str, Any]] = {}
        for sname in compat:
            results[sname] = _run_file_with_solver(path, sname, limit, workspace_root=folder)
        entries.append({
            "id": rel_id,
            "name": rel_id,
            "repo": repo,
            "title": rel_id,
            "category": repo,
            "problem_types": ptypes,
            "compatible_solvers": compat,
            "probe_error": probe.get("error"),
            "results": results,
            "agreement": compute_objective_agreement(results, obj_tol=obj_tol),
        })
    return entries


def run_corpus_comparison(
    cache: Path,
    requested_solvers: Optional[Iterable[str]] = None,
    only: str = "",
    jobs: int = 4,
    limit: float = 5.0,
    obj_tol: float = 1e-4,
) -> dict[str, Any]:
    """Compare all available compatible solvers across the external pinned 47-repo public corpus."""
    solvers_info, skipped_solvers = discover_solvers(requested_solvers)
    selected_solvers = [s for s in solvers_info if s.get("selected")]

    cache.mkdir(parents=True, exist_ok=True)
    needle = only.strip().lower()
    chosen = [entry for entry in CORPUS if needle in entry[0].lower()]
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        archives = dict(zip(chosen, pool.map(lambda e: fetch(cache, e[0], e[1]), chosen)))
    with tempfile.TemporaryDirectory() as temp, concurrent.futures.ThreadPoolExecutor(jobs) as pool:
        folders = {entry: Path(temp, slug(*entry[:2])) for entry in chosen}
        for entry in chosen:
            unpack(archives[entry], entry[1], folders[entry])
        found = {entry: main_files(folders[entry]) for entry in chosen}
        tasks: dict[tuple[Any, Path], list[Path]] = collections.defaultdict(list)
        for entry, (programs, _) in found.items():
            for path in programs:
                tasks[entry, path.parent].append(path)
        order = sorted(tasks.items(), key=lambda task: -len(task[1]))
        parts = list(
            pool.map(
                lambda task: _compare_corpus_folder(
                    task[0][0][0], folders[task[0][0]], task[1], selected_solvers, limit, obj_tol
                ),
                order,
            )
        )
    models_out = sorted((m for part in parts for m in part), key=lambda m: m["id"])
    skipped_lib = sum(skipped for _, skipped in found.values())
    return _summarize_comparison(
        scope="corpus",
        solvers_info=solvers_info,
        skipped_solvers=skipped_solvers,
        models=models_out,
        limit=limit,
        obj_tol=obj_tol,
        skipped_library_copies=skipped_lib,
    )


# ---------------------------------------------------------------------------
# Baseline diff and regression checks
# ---------------------------------------------------------------------------


def _status_rank(entry: dict[str, Any]) -> int:
    if not entry.get("passed"):
        return 0
    return _STATUS_RANK.get(str(entry.get("model_status") or "").upper(), 1)


def _model_matches_only(model: dict[str, Any], scope: str, needle: str) -> bool:
    if not needle:
        return True
    if scope == "corpus":
        repo = model.get("repo") or model.get("category")
        if repo:
            return needle in str(repo).lower()
        return needle in str(model.get("id", "")).lower()
    fields = [
        str(model.get("id", "")).lower(),
        str(model.get("name", "")).lower(),
        str(model.get("title", "")).lower(),
        str(model.get("category", "")).lower(),
        *(str(pt).lower() for pt in model.get("problem_types", [])),
    ]
    return any(needle in f for f in fields)


def compare_with_baseline(
    current: Any,
    baseline: Any,
    *,
    max_pass_drop: int = 0,
    max_slowdown_factor: float = 2.0,
    min_baseline_seconds: float = 0.05,
    obj_tol: float = 1e-4,
    baseline_label: str = "",
    only: str = "",
    requested_solvers: Optional[Iterable[str]] = None,
) -> dict[str, Any]:
    """Compare current benchmark JSON against a previous baseline JSON and enforce regression thresholds.

    Supports both ``compare_solvers`` reports (dicts with ``mode == "compare_solvers"``) and
    standard corpus sweep reports (either a list of program result dicts or a dict with ``results``).
    """
    if isinstance(current, dict) and current.get("mode") == "compare_solvers":
        return _compare_solver_reports(
            current,
            baseline,
            max_pass_drop=max_pass_drop,
            max_slowdown_factor=max_slowdown_factor,
            min_baseline_seconds=min_baseline_seconds,
            obj_tol=obj_tol,
            baseline_label=baseline_label,
            only=only,
            requested_solvers=requested_solvers,
        )
    return _compare_sweep_reports(
        current,
        baseline,
        max_pass_drop=max_pass_drop,
        max_slowdown_factor=max_slowdown_factor,
        min_baseline_seconds=min_baseline_seconds,
        baseline_label=baseline_label,
        only=only,
    )


def _compare_solver_reports(
    current: dict[str, Any],
    baseline: Any,
    *,
    max_pass_drop: int,
    max_slowdown_factor: float,
    min_baseline_seconds: float,
    obj_tol: float,
    baseline_label: str,
    only: str = "",
    requested_solvers: Optional[Iterable[str]] = None,
) -> dict[str, Any]:
    if not isinstance(baseline, dict) or baseline.get("mode") != "compare_solvers":
        return {
            "baseline": baseline_label,
            "passed": False,
            "thresholds": {
                "max_pass_drop": max_pass_drop,
                "max_slowdown_factor": max_slowdown_factor,
                "min_baseline_seconds": min_baseline_seconds,
                "obj_tol": obj_tol,
            },
            "solver_deltas": {},
            "regressions": [
                {"kind": "schema_mismatch", "message": "Baseline JSON is not a compare_solvers report"}
            ],
            "warnings": [],
            "improvements": [],
        }

    regressions: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    improvements: list[dict[str, Any]] = []
    pass_to_fail_events: list[dict[str, Any]] = []

    scope = str(current.get("scope") or baseline.get("scope") or "")
    needle = only.strip().lower()
    raw_base_models = {m["id"]: m for m in baseline.get("models", [])}
    if needle:
        base_models = {
            mid: m for mid, m in raw_base_models.items()
            if _model_matches_only(m, scope=scope, needle=needle)
        }
    else:
        base_models = raw_base_models
    curr_models = {m["id"]: m for m in current.get("models", [])}

    solver_filter: Optional[set[str]] = None
    if requested_solvers is not None:
        solver_filter = {s.strip().lower() for s in requested_solvers if s.strip()}

    common_model_ids = sorted(set(base_models) & set(curr_models))

    # Track per-solver common/vanished pass & timing deltas
    solver_common: dict[str, dict[str, Any]] = {}
    total_base_passed = 0
    total_curr_passed = 0
    overlapping_pairs = 0
    vanished_passing = 0

    def _solver_bucket(sname: str) -> dict[str, Any]:
        return solver_common.setdefault(
            sname,
            {
                "common_models": 0,
                "baseline_passed": 0,
                "current_passed": 0,
                "baseline_seconds": 0.0,
                "current_seconds": 0.0,
                "eligible_baseline_seconds": 0.0,
                "eligible_current_seconds": 0.0,
            },
        )

    for mid in sorted(base_models):
        bm = base_models[mid]
        b_res_raw = bm.get("results", {})
        b_res = {
            s: r for s, r in b_res_raw.items()
            if solver_filter is None or s.lower() in solver_filter
        }
        cm = curr_models.get(mid)

        if cm is None:
            for sname in sorted(b_res):
                br = b_res[sname]
                if bool(br.get("passed")):
                    sc = _solver_bucket(sname)
                    sc["common_models"] += 1
                    sc["baseline_passed"] += 1
                    total_base_passed += 1
                    vanished_passing += 1
                    pass_to_fail_events.append({
                        "kind": "missing_result",
                        "model": mid,
                        "solver": sname,
                        "baseline_status": br.get("model_status"),
                        "current_status": None,
                        "message": (
                            f"{mid} [{sname}]: vanished from current run "
                            f"(was PASS ({br.get('model_status')}) in baseline)"
                        ),
                    })
            continue

        c_res_raw = cm.get("results", {})
        c_res = {
            s: r for s, r in c_res_raw.items()
            if solver_filter is None or s.lower() in solver_filter
        }

        # Flag only NEW cross-solver objective mismatches (pre-existing baseline mismatches do not self-fail)
        if solver_filter is None:
            b_agree = bm.get("agreement") or compute_objective_agreement(b_res, obj_tol=obj_tol)
            c_agree = cm.get("agreement") or compute_objective_agreement(c_res, obj_tol=obj_tol)
        else:
            b_agree = compute_objective_agreement(b_res, obj_tol=obj_tol)
            c_agree = compute_objective_agreement(c_res, obj_tol=obj_tol)

        if c_agree.get("status") == "mismatch" and b_agree.get("status") != "mismatch":
            regressions.append({
                "kind": "objective_mismatch",
                "model": mid,
                "message": (
                    f"{mid}: cross-solver objective mismatch across {c_agree.get('solvers_compared')} "
                    f"(max_diff={_fmt_viol(c_agree.get('max_diff'))}, rel_diff={_fmt_viol(c_agree.get('rel_diff'))})"
                ),
            })
        elif b_agree.get("status") == "mismatch" and c_agree.get("status") == "agree":
            improvements.append({
                "kind": "objective_agreement_improved",
                "model": mid,
                "message": f"{mid}: cross-solver objective mismatch resolved across {c_agree.get('solvers_compared')}",
            })

        for sname in sorted(b_res):
            br = b_res[sname]
            b_pass = bool(br.get("passed"))

            if sname not in c_res:
                if b_pass:
                    sc = _solver_bucket(sname)
                    sc["common_models"] += 1
                    sc["baseline_passed"] += 1
                    total_base_passed += 1
                    vanished_passing += 1
                    reason = cm.get("probe_error") or "missing from current results"
                    pass_to_fail_events.append({
                        "kind": "missing_result",
                        "model": mid,
                        "solver": sname,
                        "baseline_status": br.get("model_status"),
                        "current_status": None,
                        "message": (
                            f"{mid} [{sname}]: vanished from current run ({reason}; "
                            f"was PASS ({br.get('model_status')}) in baseline)"
                        ),
                    })
                continue

            cr = c_res[sname]
            c_pass = bool(cr.get("passed"))
            overlapping_pairs += 1

            sc = _solver_bucket(sname)
            sc["common_models"] += 1
            if b_pass:
                sc["baseline_passed"] += 1
                total_base_passed += 1
            if c_pass:
                sc["current_passed"] += 1
                total_curr_passed += 1

            # Status regression / improvement
            b_rank = _status_rank(br)
            c_rank = _status_rank(cr)
            if b_pass and not c_pass:
                pass_to_fail_events.append({
                    "kind": "status_regression",
                    "model": mid,
                    "solver": sname,
                    "baseline_status": br.get("model_status"),
                    "current_status": cr.get("model_status"),
                    "message": (
                        f"{mid} [{sname}]: regressed from PASS ({br.get('model_status')}) "
                        f"to FAIL ({cr.get('model_status') or cr.get('error') or 'FAIL'})"
                    ),
                })
            elif c_rank < b_rank:
                regressions.append({
                    "kind": "status_regression",
                    "model": mid,
                    "solver": sname,
                    "baseline_status": br.get("model_status"),
                    "current_status": cr.get("model_status"),
                    "message": (
                        f"{mid} [{sname}]: status downgraded from "
                        f"{br.get('model_status')} to {cr.get('model_status')}"
                    ),
                })
            elif c_rank > b_rank:
                improvements.append({
                    "kind": "status_improvement",
                    "model": mid,
                    "solver": sname,
                    "message": (
                        f"{mid} [{sname}]: status improved from "
                        f"{br.get('model_status') or 'FAIL'} to {cr.get('model_status') or 'PASS'}"
                    ),
                })

            if b_pass and c_pass:
                # Objective drift check
                b_obj = _finite_or_none(br.get("objective"))
                c_obj = _finite_or_none(cr.get("objective"))
                if b_obj is not None and c_obj is not None:
                    diff = abs(c_obj - b_obj)
                    scale = max(1.0, abs(b_obj), abs(c_obj))
                    if diff > obj_tol * scale:
                        regressions.append({
                            "kind": "objective_drift",
                            "model": mid,
                            "solver": sname,
                            "baseline_objective": b_obj,
                            "current_objective": c_obj,
                            "diff": diff,
                            "message": (
                                f"{mid} [{sname}]: objective drifted from {b_obj:.6g} to {c_obj:.6g} "
                                f"(diff={diff:.3e})"
                            ),
                        })

                # Timing check
                b_sec = float(br.get("seconds", 0.0))
                c_sec = float(cr.get("seconds", 0.0))
                sc["baseline_seconds"] += b_sec
                sc["current_seconds"] += c_sec
                if b_sec >= min_baseline_seconds:
                    sc["eligible_baseline_seconds"] += b_sec
                    sc["eligible_current_seconds"] += c_sec
                    if c_sec > b_sec * max_slowdown_factor:
                        ratio = c_sec / b_sec
                        regressions.append({
                            "kind": "slowdown",
                            "model": mid,
                            "solver": sname,
                            "baseline_seconds": round(b_sec, 6),
                            "current_seconds": round(c_sec, 6),
                            "slowdown_factor": round(ratio, 3),
                            "message": (
                                f"{mid} [{sname}]: slowed down {ratio:.2f}x "
                                f"({b_sec:.4f}s -> {c_sec:.4f}s, limit {max_slowdown_factor:.2f}x)"
                            ),
                        })

    if len(pass_to_fail_events) > max_pass_drop:
        regressions.extend(pass_to_fail_events)
    elif pass_to_fail_events:
        warnings.extend(pass_to_fail_events)

    # Per-solver aggregate pass-drop and slowdown checks
    solver_deltas: dict[str, dict[str, Any]] = {}
    for sname in sorted(solver_common):
        sc = solver_common[sname]
        pass_delta = sc["current_passed"] - sc["baseline_passed"]
        b_tot = round(sc["baseline_seconds"], 6)
        c_tot = round(sc["current_seconds"], 6)
        factor = round(c_tot / b_tot, 4) if b_tot > 0 else None
        solver_deltas[sname] = {
            "common_models": sc["common_models"],
            "baseline_passed": sc["baseline_passed"],
            "current_passed": sc["current_passed"],
            "pass_delta": pass_delta,
            "baseline_seconds": b_tot,
            "current_seconds": c_tot,
            "slowdown_factor": factor,
        }
        if pass_delta < -max_pass_drop:
            regressions.append({
                "kind": "pass_drop",
                "solver": sname,
                "pass_delta": pass_delta,
                "message": (
                    f"solver {sname}: passed count dropped by {-pass_delta} "
                    f"({sc['baseline_passed']} -> {sc['current_passed']}, max drop {max_pass_drop})"
                ),
            })
        elig_b = sc["eligible_baseline_seconds"]
        elig_c = sc["eligible_current_seconds"]
        if elig_b >= min_baseline_seconds and elig_c > elig_b * max_slowdown_factor:
            ratio = elig_c / elig_b
            regressions.append({
                "kind": "solver_slowdown",
                "solver": sname,
                "baseline_seconds": round(elig_b, 6),
                "current_seconds": round(elig_c, 6),
                "slowdown_factor": round(ratio, 3),
                "message": (
                    f"solver {sname}: total time slowed down {ratio:.2f}x "
                    f"({elig_b:.4f}s -> {elig_c:.4f}s, limit {max_slowdown_factor:.2f}x)"
                ),
            })

    total_pass_delta = total_curr_passed - total_base_passed
    if total_pass_delta < -max_pass_drop:
        regressions.append({
            "kind": "total_pass_drop",
            "pass_delta": total_pass_delta,
            "message": (
                f"overall: passed runs dropped by {-total_pass_delta} "
                f"({total_base_passed} -> {total_curr_passed}, max drop {max_pass_drop})"
            ),
        })

    if overlapping_pairs == 0 and (vanished_passing == 0 or not regressions):
        regressions.append({
            "kind": "no_overlap",
            "message": "No overlapping benchmark entries compared against baseline",
        })

    return {
        "baseline": baseline_label,
        "passed": len(regressions) == 0,
        "thresholds": {
            "max_pass_drop": max_pass_drop,
            "max_slowdown_factor": max_slowdown_factor,
            "min_baseline_seconds": min_baseline_seconds,
            "obj_tol": obj_tol,
        },
        "common_models": len(common_model_ids),
        "compared_pairs": overlapping_pairs,
        "vanished_passing": vanished_passing,
        "baseline_total_passed": total_base_passed,
        "current_total_passed": total_curr_passed,
        "total_pass_delta": total_pass_delta,
        "solver_deltas": solver_deltas,
        "regressions": regressions,
        "warnings": warnings,
        "improvements": improvements,
    }


def _extract_sweep_list(payload: Any) -> Optional[list[dict[str, Any]]]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict) and isinstance(payload.get("results"), list):
        return payload["results"]
    return None


def _compare_sweep_reports(
    current: Any,
    baseline: Any,
    *,
    max_pass_drop: int,
    max_slowdown_factor: float,
    min_baseline_seconds: float,
    baseline_label: str,
    only: str = "",
) -> dict[str, Any]:
    curr_list = _extract_sweep_list(current)
    base_list = _extract_sweep_list(baseline)
    if curr_list is None or base_list is None:
        return {
            "baseline": baseline_label,
            "passed": False,
            "thresholds": {
                "max_pass_drop": max_pass_drop,
                "max_slowdown_factor": max_slowdown_factor,
                "min_baseline_seconds": min_baseline_seconds,
            },
            "regressions": [{"kind": "schema_mismatch", "message": "Incompatible sweep JSON format"}],
            "warnings": [],
            "improvements": [],
        }

    needle = only.strip().lower()
    raw_base_by_file = {r["file"]: r for r in base_list if "file" in r}
    if needle:
        base_by_file = {
            fname: r for fname, r in raw_base_by_file.items()
            if needle in str(r.get("repo") or fname).lower()
        }
    else:
        base_by_file = raw_base_by_file
    curr_by_file = {r["file"]: r for r in curr_list if "file" in r}
    common_files = sorted(set(base_by_file) & set(curr_by_file))
    missing_files = sorted(set(base_by_file) - set(curr_by_file))

    stage_order = {s: idx for idx, s in enumerate(STAGES)}
    regressions: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    improvements: list[dict[str, Any]] = []
    pass_to_fail_events: list[dict[str, Any]] = []

    base_ok = 0
    curr_ok = 0
    vanished_ok = 0
    eligible_base_sec = 0.0
    eligible_curr_sec = 0.0

    for fname in missing_files:
        br = base_by_file[fname]
        b_stage = str(br.get("stage", "preprocess"))
        if b_stage == "ok":
            base_ok += 1
            vanished_ok += 1
            pass_to_fail_events.append({
                "kind": "missing_result",
                "file": fname,
                "baseline_stage": b_stage,
                "current_stage": None,
                "message": f"{fname}: vanished from current run (was ok in baseline)",
            })

    for fname in common_files:
        br = base_by_file[fname]
        cr = curr_by_file[fname]
        b_stage = str(br.get("stage", "preprocess"))
        c_stage = str(cr.get("stage", "preprocess"))
        if b_stage == "ok":
            base_ok += 1
        if c_stage == "ok":
            curr_ok += 1
        if b_stage == "ok" and c_stage != "ok":
            pass_to_fail_events.append({
                "kind": "stage_regression",
                "file": fname,
                "baseline_stage": b_stage,
                "current_stage": c_stage,
                "message": f"{fname}: stage regressed from {b_stage} to {c_stage}",
            })
        elif stage_order.get(c_stage, -1) < stage_order.get(b_stage, -1):
            regressions.append({
                "kind": "stage_regression",
                "file": fname,
                "baseline_stage": b_stage,
                "current_stage": c_stage,
                "message": f"{fname}: stage regressed from {b_stage} to {c_stage}",
            })
        elif stage_order.get(c_stage, -1) > stage_order.get(b_stage, -1):
            improvements.append({
                "kind": "stage_improvement",
                "file": fname,
                "message": f"{fname}: stage improved from {b_stage} to {c_stage}",
            })
        if b_stage == "ok" and c_stage == "ok":
            b_sec = float(br.get("seconds", 0.0))
            c_sec = float(cr.get("seconds", 0.0))
            if b_sec >= min_baseline_seconds:
                eligible_base_sec += b_sec
                eligible_curr_sec += c_sec
                if c_sec > b_sec * max_slowdown_factor:
                    ratio = c_sec / b_sec
                    regressions.append({
                        "kind": "slowdown",
                        "file": fname,
                        "baseline_seconds": b_sec,
                        "current_seconds": c_sec,
                        "slowdown_factor": round(ratio, 3),
                        "message": f"{fname}: slowed down {ratio:.2f}x ({b_sec:.4f}s -> {c_sec:.4f}s)",
                    })

    if len(pass_to_fail_events) > max_pass_drop:
        regressions.extend(pass_to_fail_events)
    elif pass_to_fail_events:
        warnings.extend(pass_to_fail_events)

    pass_delta = curr_ok - base_ok
    if pass_delta < -max_pass_drop:
        regressions.append({
            "kind": "pass_drop",
            "pass_delta": pass_delta,
            "message": f"ok programs dropped by {-pass_delta} ({base_ok} -> {curr_ok}, max drop {max_pass_drop})",
        })
    if eligible_base_sec >= min_baseline_seconds and eligible_curr_sec > eligible_base_sec * max_slowdown_factor:
        ratio = eligible_curr_sec / eligible_base_sec
        regressions.append({
            "kind": "total_slowdown",
            "baseline_seconds": round(eligible_base_sec, 6),
            "current_seconds": round(eligible_curr_sec, 6),
            "slowdown_factor": round(ratio, 3),
            "message": (
                f"total ok runtime slowed down {ratio:.2f}x "
                f"({eligible_base_sec:.4f}s -> {eligible_curr_sec:.4f}s)"
            ),
        })

    if len(common_files) == 0 and (vanished_ok == 0 or not regressions):
        regressions.append({
            "kind": "no_overlap",
            "message": "No overlapping benchmark entries compared against baseline",
        })

    return {
        "baseline": baseline_label,
        "passed": len(regressions) == 0,
        "thresholds": {
            "max_pass_drop": max_pass_drop,
            "max_slowdown_factor": max_slowdown_factor,
            "min_baseline_seconds": min_baseline_seconds,
        },
        "common_files": len(common_files),
        "vanished_ok": vanished_ok,
        "baseline_ok": base_ok,
        "current_ok": curr_ok,
        "pass_delta": pass_delta,
        "regressions": regressions,
        "warnings": warnings,
        "improvements": improvements,
    }


# ---------------------------------------------------------------------------
# Report rendering (standard sweep & solver comparison)
# ---------------------------------------------------------------------------

CATEGORIES = [  # the first pattern that matches names the category; {1} is its first group
    (r"CRASH (\w+)", "crash: {1}"),
    (r"time limit", "time limit of the sweep"),
    (r"substitute IPOPT is not", "needs the optional IPOPT"),
    (r"'%'|token '%'", "undefined %variable%: a part of another program"),
    (r"--allow-exec", "needs --allow-exec ($call, execute, embedded code)"),
    (r"file not found|does not exist|No such file|Cannot open", "input file missing from the repository"),
    (r"Unsupported GAMS directive '\$(\w+)", "directive ${1}"),
    (r"\$on(\w+) is not yet supported", "directive $on{1}"),
    (r"Unknown or unsupported option '(\w+)'", "option {1}"),
    (r"Unsupported (?:system variable|condition) (\S+)", "compile-time {1}"),
    (r"GAMS option (%gams\.\w+%)", "compile-time {1}"),
    (r"[Ff]unction '?(\w+)'? is not", "function {1}"),
    (r"(?:Unknown problem type|Models? (?:of )?type) '?(\w+)", "model type {1}"),
    (r"(?:Unknown domain set|Cannot assign to undeclared symbol) ", "undeclared symbol: a part of another program"),
    (r"attribute '\.?(\w+)'", "attribute .{1}"),
]


def category(message: str) -> str:
    message = re.sub(r"^.*?(?:line \d+(?:, col(?:umn)? \d+)?\)?:?\s+|:\d+(?::\d+)?:\s+)", "", message.split("\n")[0])
    for pattern, name in CATEGORIES:
        if match := re.search(pattern, message):
            return name.replace("{1}", (match.groups() or ("",))[0].lower())
    return re.sub(r"\s+", " ", re.sub(r"'[^']*'|\"[^\"]*\"|\d[\d.e+-]*", "…", message))[:110]


def report(results: Iterable[dict[str, Any]], skipped: int, baseline_diff: Optional[dict[str, Any]] = None) -> str:
    results = list(results)
    reached = collections.Counter(r["stage"] for r in results)
    total_sec = sum(float(r.get("seconds", 0.0)) for r in results)
    rss_vals = [float(r["peak_rss_mb"]) for r in results if r.get("peak_rss_mb") is not None]
    meta_parts = [f"Engine: {_active_engine()['label']}"]
    if total_sec > 0:
        meta_parts.append(f"Total program time: {total_sec:.1f} s")
    if rss_vals:
        meta_parts.append(f"Max peak RSS: {max(rss_vals):.1f} MiB")
    lines = [
        f"Programs: {len(results)} from {len({r['repo'] for r in results})} repositories "
        f"({skipped} GAMS Model Library copies left out)",
        " | ".join(meta_parts),
        "",
        "| Outcome | Programs |",
        "|---|---:|",
    ]
    lines += [f"| {OUTCOMES.get(s, 'stops in ' + s)} | {reached[s]} |" for s in reversed(STAGES)]
    seen: dict[str, tuple[set[str], set[str]]] = collections.defaultdict(lambda: (set(), set()))
    for r in results:
        for message in r["errors"]:
            files, repos = seen[category(message)]
            files.add(r["file"])
            repos.add(r["repo"])
    lines += ["", "| Rank | Category | Programs | Repositories |", "|---:|---|---:|---:|"]
    ranked = sorted(seen.items(), key=lambda kv: (-len(kv[1][1]), -len(kv[1][0]), kv[0]))
    lines += [
        f"| {n} | {name.replace('|', chr(92) + '|')} | {len(f)} | {len(r)} |"
        for n, (name, (f, r)) in enumerate(ranked, 1)
    ]
    if baseline_diff is not None:
        lines += ["", *_render_baseline_lines(baseline_diff)]
    return "\n".join(lines) + "\n"


def _fmt_float(val: Optional[float], spec: str = ".6g") -> str:
    if val is None or not math.isfinite(val):
        return "—"
    return format(val, spec)


def _fmt_viol(val: Optional[float]) -> str:
    if val is None or not math.isfinite(val):
        return "—"
    return f"{val:.2e}"


def _esc_md(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def _render_baseline_lines(diff: dict[str, Any]) -> list[str]:
    status_label = "PASS" if diff.get("passed") else f"FAIL ({len(diff.get('regressions', []))} regression(s))"
    thresh = diff.get("thresholds", {})
    lines = [
        "## Baseline Comparison",
        "",
        f"- **Status:** {status_label}",
        f"- **Baseline:** `{diff.get('baseline') or 'previous'}`",
        f"- **Thresholds:** `max_pass_drop={thresh.get('max_pass_drop')}`, "
        f"`max_slowdown_factor={thresh.get('max_slowdown_factor')}x`, "
        f"`min_baseline_seconds={thresh.get('min_baseline_seconds')}s`",
    ]
    solver_deltas = diff.get("solver_deltas") or {}
    if solver_deltas:
        lines += [
            "",
            "| Solver | Common Models | Baseline Passed | Current Passed | Pass Delta | Baseline Time (s) | Current Time (s) | Speed Ratio |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for sname, sd in solver_deltas.items():
            ratio_s = f"{sd['slowdown_factor']:.2f}x" if sd.get("slowdown_factor") is not None else "—"
            delta = sd["pass_delta"]
            delta_s = f"+{delta}" if delta > 0 else str(delta)
            lines.append(
                f"| `{sname}` | {sd['common_models']} | {sd['baseline_passed']} | {sd['current_passed']} "
                f"| {delta_s} | {sd['baseline_seconds']:.4f} | {sd['current_seconds']:.4f} | {ratio_s} |"
            )
    regs = diff.get("regressions") or []
    if regs:
        lines += ["", "### Regressions", ""]
        for reg in regs:
            lines.append(f"- **[{reg.get('kind', 'regression')}]** {_esc_md(str(reg.get('message', '')))}")
    warns = diff.get("warnings") or []
    if warns:
        lines += ["", "### Tolerated Drops (within threshold)", ""]
        for warn in warns:
            lines.append(f"- **[{warn.get('kind', 'warning')}]** {_esc_md(str(warn.get('message', '')))}")
    imps = diff.get("improvements") or []
    if imps:
        lines += ["", "### Improvements", ""]
        for imp in imps:
            lines.append(f"- **[{imp.get('kind', 'improvement')}]** {_esc_md(str(imp.get('message', '')))}")
    return lines


def render_comparison_markdown(data: dict[str, Any]) -> str:
    """Render a deterministic Markdown comparison report suitable for docs and $GITHUB_STEP_SUMMARY."""
    avail = ", ".join(f"`{s}`" for s in data.get("available_solvers", [])) or "none"
    unavail = ", ".join(f"`{s}`" for s in data.get("unavailable_solvers", [])) or "none"
    summary = data["summary"]
    pass_rate = summary.get("overall_pass_rate")
    pass_rate_s = f"{100.0 * pass_rate:.1f}%" if pass_rate is not None else "—"

    lines = [
        "# OpenGAMS Solver Comparison Report",
        "",
        f"- **Scope:** `{data['scope']}` ({summary['total_models']} model(s), {summary['total_runs']} solver run(s), "
        f"{summary['total_passed']}/{summary['total_runs']} passed, {pass_rate_s})",
        f"- **Environment:** OpenGAMS `{data['opengams_version']}` (`{data['git_sha']}`), Python `{data['python_version']}`",
        f"- **Engine:** `{data.get('engine') or _active_engine()['label']}`",
        f"- **Available solvers:** {avail}",
        f"- **Unavailable optional solvers:** {unavail}",
    ]
    if summary.get("max_peak_rss_mb") is not None:
        lines.append(f"- **Max peak RSS:** {summary['max_peak_rss_mb']:.1f} MiB")
    if data.get("skipped_solvers"):
        skipped = ", ".join(f"`{s}`" for s in data["skipped_solvers"])
        lines.append(f"- **Requested but skipped (unavailable):** {skipped}")
    if data.get("skipped_library_copies"):
        lines.append(f"- **GAMS Model Library copies excluded:** {data['skipped_library_copies']}")

    lines += [
        "",
        "## Solver Summary",
        "",
        "| Solver | Kind | Supported Types | Attempted | Passed | Pass Rate | Total Time (s) | Peak RSS (MiB) | Max Residual |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    by_solver = summary.get("by_solver", {})
    for sname, stats in by_solver.items():
        kind = "built-in" if stats["builtin"] else "optional"
        types_s = ", ".join(stats["supported_types"])
        pr = f"{100.0 * stats['pass_rate']:.1f}%" if stats["pass_rate"] is not None else "—"
        rss_s = f"{stats['max_peak_rss_mb']:.1f}" if stats.get("max_peak_rss_mb") is not None else "—"
        lines.append(
            f"| `{sname}` | {kind} | {types_s} | {stats['attempted']} | {stats['passed']} "
            f"| {pr} | {stats['total_seconds']:.4f} | {rss_s} | {_fmt_viol(stats['max_violation'])} |"
        )

    lines += [
        "",
        "## Model-by-Solver Comparison",
        "",
        "| Model | Type | Solver | Result | ModelStatus | SolveStatus | Objective | Max Violation | Time (s) | Obj Agreement |",
        "|---|---|---|---|---|---|---:|---:|---:|---|",
    ]
    for model in data.get("models", []):
        mname = _esc_md(model["name"])
        types_s = "/".join(model["problem_types"]) if model["problem_types"] else "—"
        agree = model.get("agreement", {})
        agree_status = agree.get("status", "none")
        if agree_status == "agree":
            agree_s = f"agree (Δ={_fmt_viol(agree.get('max_diff'))})"
        elif agree_status == "mismatch":
            agree_s = f"MISMATCH (Δ={_fmt_viol(agree.get('max_diff'))})"
        else:
            agree_s = agree_status

        results = model.get("results", {})
        if not results:
            reason = _esc_md(str(model.get("probe_error") or "no compatible available solver"))[:60]
            lines.append(f"| `{mname}` | {types_s} | — | SKIP | — | — | — | — | — | {reason} |")
            continue

        for sname, res in results.items():
            verdict = "PASS" if res.get("passed") else "FAIL"
            mstat = res.get("model_status") or "—"
            sstat = res.get("solve_status") or "—"
            obj_s = _fmt_float(res.get("objective"))
            viol_s = _fmt_viol(res.get("max_violation"))
            sec_s = f"{float(res.get('seconds', 0.0)):.4f}"
            lines.append(
                f"| `{mname}` | {types_s} | `{sname}` | {verdict} | `{mstat}` | `{sstat}` "
                f"| {obj_s} | {viol_s} | {sec_s} | {agree_s} |"
            )

    if data.get("baseline_comparison") is not None:
        lines += ["", *_render_baseline_lines(data["baseline_comparison"])]

    return "\n".join(lines) + "\n"


def sweep(repo: str, folder: Path, programs: list[Path], limit: float) -> list[dict[str, Any]]:
    results = []
    for path in programs:
        start = time.monotonic()
        result = {"repo": repo, "file": f"{repo}/{path.relative_to(folder)}", **run_file(path, limit)}
        results.append(result | {"seconds": time.monotonic() - start})
    return results


def _is_path_inside_repo(cache_path: Path, repo_root: Path = ROOT) -> bool:
    """Return True if ``cache_path`` is inside ``repo_root`` (including case-variant paths)."""
    norm_cache = os.path.normcase(os.path.realpath(os.fspath(cache_path)))
    norm_root = os.path.normcase(os.path.realpath(os.fspath(repo_root)))
    try:
        if os.path.commonpath([norm_root, norm_cache]) == norm_root:
            return True
    except ValueError:
        pass
    try:
        if os.path.commonpath([norm_root.casefold(), norm_cache.casefold()]) == norm_root.casefold():
            return True
    except ValueError:
        pass
    cur = Path(os.path.abspath(os.fspath(cache_path)))
    root_real = Path(os.path.realpath(os.fspath(repo_root)))
    for candidate in (cur, *cur.parents):
        if candidate.exists():
            try:
                if os.path.samefile(candidate, root_real):
                    return True
            except OSError:
                pass
    return False


def _write_text_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def main(argv: Optional[list[str]] = None) -> int:
    cli = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    cli.add_argument(
        "--cache", "--cache-dir", dest="cache", type=Path,
        help="folder for external corpus downloads, strictly outside this repository",
    )
    cli.add_argument("--json", "--json-out", dest="json_out", type=Path, help="path to write JSON results")
    cli.add_argument("--markdown", "--markdown-out", dest="markdown_out", type=Path, help="path to write Markdown report")
    cli.add_argument("--only", default="", help="filter repositories (corpus) or model names/types (builtin)")
    cli.add_argument("--jobs", type=int, default=4, help="parallel workers for corpus runs")
    cli.add_argument("--limit", "--timeout", dest="limit", type=float, default=5.0, help="seconds per program/solve")
    cli.add_argument(
        "--backend", choices=("auto", "rust", "python"), default=None,
        help="OpenGAMS execution backend (sets OPENGAMS_BACKEND; default: inherit environment / auto)",
    )
    cli.add_argument(
        "--compare-solvers", action="store_true",
        help="compare all compatible available solver backends per model",
    )
    cli.add_argument(
        "--builtin", action="store_true",
        help="run on the built-in 7-model library instead of downloading the external 47-repo corpus",
    )
    cli.add_argument(
        "--solvers", default="",
        help="comma-separated list of solver names to include in --compare-solvers (unavailable solvers skipped)",
    )
    cli.add_argument(
        "--compare-baseline", type=Path, default=None,
        help="previous JSON report to diff against for regression checks",
    )
    cli.add_argument(
        "--max-pass-drop", type=int, default=0,
        help="maximum allowed drop in passing count vs. baseline before nonzero exit (default: 0)",
    )
    cli.add_argument(
        "--max-slowdown-factor", type=float, default=2.0,
        help="maximum allowed runtime slowdown factor vs. baseline before nonzero exit (default: 2.0)",
    )
    cli.add_argument(
        "--min-baseline-seconds", type=float, default=0.05,
        help="minimum baseline runtime in seconds before slowdown factor is enforced (default: 0.05)",
    )
    cli.add_argument(
        "--obj-tol", type=float, default=1e-4,
        help="relative/absolute tolerance for cross-solver objective agreement (default: 1e-4)",
    )
    # Internal subprocess worker flags
    cli.add_argument("--check", metavar="FILE", help=argparse.SUPPRESS)
    cli.add_argument("--check-solver", metavar="FILE", help=argparse.SUPPRESS)
    cli.add_argument("--worker-solver", default="", help=argparse.SUPPRESS)
    cli.add_argument("--probe-types", metavar="FILE", help=argparse.SUPPRESS)

    args = cli.parse_args(argv)

    prev_backend = os.environ.get("OPENGAMS_BACKEND")
    if args.backend is not None:
        os.environ["OPENGAMS_BACKEND"] = args.backend
    try:
        return _run_cli(cli, args)
    finally:
        if args.backend is not None:
            if prev_backend is None:
                os.environ.pop("OPENGAMS_BACKEND", None)
            else:
                os.environ["OPENGAMS_BACKEND"] = prev_backend


def _run_cli(cli: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    if args.check:
        print("\n" + json.dumps(check(args.check), allow_nan=False))
        return 0
    if args.probe_types:
        print("\n" + json.dumps(probe_problem_types(args.probe_types), allow_nan=False))
        return 0
    if args.check_solver:
        file = Path(args.check_solver)
        source = file.read_text(encoding="utf-8", errors="replace")
        res = benchmark_source(source, solver_name=args.worker_solver, base_dir=str(file.parent), filename=file.name)
        print("\n" + json.dumps(res, allow_nan=False))
        return 0

    if not args.builtin:
        if args.cache is None or _is_path_inside_repo(args.cache, ROOT):
            cli.error("--cache / --cache-dir must name a folder outside this repository: the models are not ours to commit")

    baseline_data: Any = None
    if args.compare_baseline is not None:
        if not args.compare_baseline.is_file():
            cli.error(f"--compare-baseline file not found: {args.compare_baseline}")
        baseline_data = json.loads(args.compare_baseline.read_text(encoding="utf-8"))

    requested_solvers = [s.strip() for s in args.solvers.split(",") if s.strip()] if args.solvers else None

    if args.compare_solvers or args.builtin:
        if args.builtin:
            data = run_builtin_comparison(
                requested_solvers=requested_solvers,
                only=args.only,
                limit=args.limit,
                obj_tol=args.obj_tol,
            )
        else:
            data = run_corpus_comparison(
                cache=args.cache,
                requested_solvers=requested_solvers,
                only=args.only,
                jobs=args.jobs,
                limit=args.limit,
                obj_tol=args.obj_tol,
            )

        exit_code = 0
        if baseline_data is not None:
            diff = compare_with_baseline(
                data,
                baseline_data,
                max_pass_drop=args.max_pass_drop,
                max_slowdown_factor=args.max_slowdown_factor,
                min_baseline_seconds=args.min_baseline_seconds,
                obj_tol=args.obj_tol,
                baseline_label=str(args.compare_baseline),
                only=args.only,
                requested_solvers=requested_solvers,
            )
            data["baseline_comparison"] = diff
            if not diff["passed"]:
                exit_code = 1

        text = render_comparison_markdown(data)
        if args.json_out:
            _write_text_file(args.json_out, json.dumps(data, indent=2, allow_nan=False) + "\n")
        if args.markdown_out:
            _write_text_file(args.markdown_out, text)
        print(text, end="")
        if exit_code != 0:
            for reg in data["baseline_comparison"]["regressions"]:
                print(f"REGRESSION: {reg['message']}", file=sys.stderr)
        return exit_code

    # Standard 47-repo public corpus failure-ranking sweep
    args.cache.mkdir(parents=True, exist_ok=True)
    needle = args.only.strip().lower()
    chosen = [entry for entry in CORPUS if needle in entry[0].lower()]
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        archives = dict(zip(chosen, pool.map(lambda e: fetch(args.cache, e[0], e[1]), chosen)))
    with tempfile.TemporaryDirectory() as temp, concurrent.futures.ThreadPoolExecutor(args.jobs) as pool:
        folders = {entry: Path(temp, slug(*entry[:2])) for entry in chosen}
        for entry in chosen:
            unpack(archives[entry], entry[1], folders[entry])
        found = {entry: main_files(folders[entry]) for entry in chosen}
        tasks: dict[tuple[Any, Path], list[Path]] = collections.defaultdict(list)
        for entry, (programs, _) in found.items():
            for path in programs:
                tasks[entry, path.parent].append(path)
        # the folders with most programs first, which keeps all jobs busy until the end
        order = sorted(tasks.items(), key=lambda task: -len(task[1]))
        parts = list(pool.map(lambda task: sweep(task[0][0][0], folders[task[0][0]], task[1], args.limit), order))
    results = sorted((r for part in parts for r in part), key=lambda r: r["file"])

    exit_code = 0
    baseline_diff: Optional[dict[str, Any]] = None
    if baseline_data is not None:
        baseline_diff = compare_with_baseline(
            results,
            baseline_data,
            max_pass_drop=args.max_pass_drop,
            max_slowdown_factor=args.max_slowdown_factor,
            min_baseline_seconds=args.min_baseline_seconds,
            baseline_label=str(args.compare_baseline),
            only=args.only,
        )
        if not baseline_diff["passed"]:
            exit_code = 1

    text = report(results, sum(skipped for _, skipped in found.values()), baseline_diff=baseline_diff)
    if args.json_out:
        _write_text_file(args.json_out, json.dumps(results, indent=1, allow_nan=False) + "\n")
    if args.markdown_out:
        _write_text_file(args.markdown_out, text)
    print(text, end="")
    if exit_code != 0 and baseline_diff is not None:
        for reg in baseline_diff["regressions"]:
            print(f"REGRESSION: {reg['message']}", file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
