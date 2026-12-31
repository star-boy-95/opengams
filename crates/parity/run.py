"""Differential replay. Keep the case store and all artifacts outside the checkout."""

from __future__ import annotations

import argparse
import atexit
import base64
import contextlib
import gzip
import hashlib
import json
import multiprocessing
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import cge_models
import economic_models
import equivalence
import gaps
import listings
import ordinary_linear
import ordinary_models
import output_files
import snapshots
import steel
from claims import audit
from controlled import scratch
from random_models import check_cancellation, program, review
from reference import REFERENCE, ROOT, observe
from observations import diff, without_notes

from scripts import corpus_sweep as corpus

if corpus.ROOT != REFERENCE.root:
    raise RuntimeError("The corpus script must come from the selected reference")

GROUPS = (
    "tests",
    "library",
    "tutorials",
    "public",
    "random",
    "random-review",
    "models",
    "ordinary",
    "cge",
    "listings",
    "steel",
    "manage",
)
STEEL = "eunseong-park/mm2004-replication"


def public(work, cache, repositories=None):
    """Apply a repository selection before unpacking or reading any source."""
    if repositories is not None:
        unknown = repositories - {name for name, _, _ in corpus.CORPUS}
        if unknown or not repositories:
            raise ValueError(f"Empty or unknown public selection: {sorted(unknown)}")
    for repo, commit, _ in corpus.CORPUS:
        if repositories is not None and repo not in repositories:
            continue
        slug = corpus.slug(repo, commit)
        folder = work / "public" / slug
        if not folder.exists():
            folder.parent.mkdir(exist_ok=True)
            with tempfile.TemporaryDirectory(dir=work) as tmp:
                out = Path(tmp, "models")
                corpus.unpack(cache / (slug + ".git"), commit, out)
                out.rename(folder)
        for file in corpus.main_files(folder)[0]:
            job = {
                "source": file.read_text(errors="replace"),
                "options": {"filename": file.name},
            }
            yield repo + "/" + str(file.relative_to(folder)), job, file.parent


def cases(group, args):
    if group == "tests":
        files = sorted((args.work / "cases").glob("*.json"))
        if not files:
            raise SystemExit("Record the test jobs with capture.py first")
        for path in files:
            job = json.loads(path.read_text())
            yield job.pop("test") + "." + path.stem[:12], job, None
    elif group == "library":
        for path in sorted((REFERENCE.root / "opengams/models").glob("*.gms")):
            yield path.stem, {"source": path.read_text()}, None
    elif group == "tutorials":
        sys.path.insert(0, str(REFERENCE.root / "tests"))
        try:
            from test_tutorials import REPO_ROOT, extract_code_blocks
        finally:
            sys.path.pop(0)
        if REPO_ROOT != REFERENCE.root:
            raise RuntimeError(
                "The tutorial reader must come from the selected reference"
            )

        for path in sorted((REFERENCE.root / "docs/tutorials").glob("*.md")):
            for block in extract_code_blocks(path):
                if block.lang == "gams":
                    yield (
                        f"{path.stem}/{block.index}",
                        {
                            "source": block.code,
                            "options": {"allow_exec": block.allow_exec},
                        },
                        None,
                    )
    elif group in ("public", "steel"):
        if not args.cache:
            raise SystemExit("Use --cache with a pinned corpus_sweep.py cache")
        repos = {STEEL} if group == "steel" else getattr(args, "public_recheck", None)
        yield from public(args.work, args.cache, repos)
    elif group == "manage":
        root = args.work / "private" / "manage"
        if not root.is_dir():
            raise SystemExit("Run manage_capture.py with a private project copy first")
        if root.resolve() != root or root.parent.stat().st_mode & 0o077:
            raise SystemExit("Use a private capture directory with mode 0700")
        REFERENCE.check_recording(root)
        for n, folder in enumerate(sorted(root.glob("job-*")), 1):
            job = json.loads((folder / "job.json").read_text())
            yield f"step-{n:03}", job, folder / "inputs"
    elif group == "listings":
        yield from listings.cases()
    elif group == "models":
        yield from economic_models.cases()
    elif group == "ordinary":
        yield from ordinary_models.cases()
        for name, source in ordinary_linear.cases():
            yield name, {"source": source}, None
    elif group == "cge":
        yield from cge_models.cases()
    elif group == "random-review":
        for seed in range(args.start, args.start + args.count):
            name, job = review(seed)
            yield name, job, None
    elif group == "random":
        for seed in range(args.start, args.start + args.count):
            yield (
                str(seed),
                {"source": program(seed), "options": {"allow_file_io": False}},
                None,
            )


def before_solve(ref, out):
    """Compare partial progress separately. Never promote a partial run to equal."""
    if "before" not in ref or "before" not in out:
        return None
    return diff(ref["before"], out["before"], False, ".before") or ""


def classify(ref, out):
    if "failure" in out:
        return "different", "engine " + out["failure"]
    if "unsupported" in out:
        problem = out["unsupported"]
        return "unsupported", f"{problem['line']}: {problem['message']}"
    if "failure" in ref:
        return "unsupported", "reference " + ref["failure"]
    why = diff(ref, out, bool(ref.get("solves")))
    return ("different", why) if why else ("equal", "")


def hashes(root):
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in root.rglob("*")
        if not p.is_symlink() and p.is_file()
    }


@contextlib.contextmanager
def isolated(job, folder, work):
    # A hyphen keeps the random suffix out of declaration spellings.
    with tempfile.TemporaryDirectory(prefix="case-", dir=work) as temp:
        dest = Path(temp, "run")
        if folder and work / "private" in folder.parents:
            shutil.copytree(folder, dest)
            cwd = dest
        elif folder:
            root = work / "public" / folder.relative_to(work / "public").parts[0]
            shutil.copytree(root, dest)
            cwd = dest / folder.relative_to(root)
        else:
            cwd = dest
            cwd.mkdir()
            for name, data in job.get("files", {}).items():
                file = cwd / name
                if cwd not in file.resolve().parents:
                    raise ValueError("invalid fixture path")
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(base64.b64decode(data))
        with contextlib.chdir(cwd):
            before = hashes(dest)
            yield dest, before


def time_limit(signum, frame):
    raise TimeoutError("job time limit")


class Runner:
    """One Rust process, with isolated state and a watchdog for every job."""

    def __init__(self, *, release_on_reply=False):
        self.proc = None
        self.release_on_reply = release_on_reply

    def close(self):
        if self.proc is not None:
            self.proc.kill()
            self.proc.wait()
            self.proc.stdin.close()
            self.proc.stdout.close()
            self.proc = None

    def send(self, message):
        self.proc.stdin.write(json.dumps(message, allow_nan=False).encode() + b"\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError(f"runner exited with {self.proc.poll()}")
        # Normalize the final observation before decoding it. A private
        # snapshot can contain millions of records. Host messages are
        # objects and must keep the actual paths until execution ends.
        if line.startswith(b"["):
            # Once the final reply has arrived, a large recording need
            # not keep the worker's heap while decoding both snapshots.
            # Host requests are objects and must keep the worker alive.
            line = line.replace(self.root, b"<work>")
            if self.release_on_reply:
                self.close()
                text = line.decode()
                del line
                return snapshots.loads(text)
        return json.loads(line)

    def hosted(self, result, managed_io=False):
        # A fixture may change process globals, install exit handlers, or
        # deliberately exit. No host state may affect a subsequent replay.
        with subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-B",
                ROOT / "crates/parity/trusted.py",
                "--trusted",
                "--engine",
                self.proc.args[0],
                *(["--managed-io"] if managed_io else []),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as host:
            try:
                while isinstance(result, dict):
                    message = result["host"]
                    while True:
                        host.stdin.write(
                            json.dumps(message, allow_nan=False).encode() + b"\n"
                        )
                        host.stdin.flush()
                        line = host.stdout.readline()
                        if not line:
                            raise RuntimeError(f"host exited with {host.poll()}")
                        reply = json.loads(line)
                        if "reply" in reply:
                            result = self.send(reply["reply"])
                            break
                        message = self.send(reply)
                host.stdin.close()
                if host.wait():
                    raise RuntimeError(f"host exited with {host.returncode}")
                return result
            finally:
                if host.poll() is None:
                    host.kill()

    def run(self, args, data, trusted=False, managed_io=False):
        self.root = json.dumps(data["options"]["io_root"], ensure_ascii=False).encode()[
            1:-1
        ]
        key = (args.bin, args.work, trusted)
        if self.proc is not None and key != self.key:
            self.close()
        self.key = key
        if self.proc is None:
            self.proc = subprocess.Popen(
                [args.bin, "--batch-host" if trusted else "--batch"],
                cwd=args.work,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
        signal.signal(signal.SIGALRM, time_limit)
        signal.setitimer(signal.ITIMER_REAL, args.timeout)
        try:
            result = self.send([str(Path.cwd()), data])
            if trusted and isinstance(result, dict):
                return self.hosted(result, managed_io)
            return result
        except BaseException:
            self.close()
            raise
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)


runner = Runner()
atexit.register(runner.close)


def reference_worker(data, timeout, *, trusted=False):
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                ROOT / "crates/parity/reference.py",
                *(["--trusted"] if trusted else []),
            ],
            env={
                **os.environ,
                "OPENGAMS_REFERENCE_ROOT": str(REFERENCE.root),
                "OPENGAMS_REFERENCE_COMMIT": REFERENCE.commit,
            },
            input=json.dumps(data).encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {"failure": "TimeoutError reference time limit"}, 0
    if proc.returncode:
        return {"failure": f"reference worker exited {proc.returncode}"}, 0
    return json.loads(proc.stdout)


def replay(job, run, args, folder=None, published=None):
    if "unavailable" in job:
        return {"failure": "fixture missing"}, 0
    with isolated(job, folder, args.work) as (root, before):
        data = {"source": job["source"], "options": job.get("options", {})}
        fixture = bool(
            not folder
            and getattr(args, "trust_fixtures", False)
            and data["options"].get("allow_exec")
        )
        if run == "python":
            if data["options"].get("allow_exec") and not fixture:
                return {"failure": "external code disabled"}, 0
            if folder or fixture:
                obs, seconds = reference_worker(data, args.timeout, trusted=fixture)
            else:
                signal.signal(signal.SIGALRM, time_limit)
                signal.setitimer(signal.ITIMER_REAL, args.timeout)
                try:
                    obs, seconds = observe(data)
                finally:
                    signal.setitimer(signal.ITIMER_REAL, 0)
        else:
            data["options"] = dict(data["options"], io_root=str(root))
            for inputs in ("system_inputs", "solve_times"):
                if inputs in job:
                    data["options"][inputs] = job[inputs]
            trusted = bool(
                folder
                and args.work / "private" in folder.parents
                and getattr(args, "trust_model", False)
            )
            managed = trusted and job.get("managed_io", False)
            with scratch(root) if managed else contextlib.nullcontext():
                obs, seconds = runner.run(args, data, trusted or fixture, managed)
            without_notes(obs)
        after = hashes(root)
        outputs = {
            k: after.get(k)
            for k in before.keys() | after.keys()
            if after.get(k) != before.get(k)
        }
        if outputs:
            output_files.retain(args.work, root, outputs)
            obs["files"] = outputs
        if run == "rust":
            if (
                published is not None
                and "state" in obs
                and "gams/results.csv" in outputs
            ):
                published.update(
                    steel.compare(folder / "published.csv", Path("results.csv"))
                )
            return obs, seconds
        # The two isolated directory names are the only path substitutions.
        encoded = json.dumps(obs, ensure_ascii=False, allow_nan=False)
        return json.loads(encoded.replace(str(root), "<work>")), seconds


def attempt(*args):
    try:
        return replay(*args)
    except Exception as exc:  # noqa: BLE001 - record crashes and continue the sweep
        return {"failure": f"{type(exc).__name__} {str(exc)[:250]}"}, 0


def cache_key(job, name):
    tag = [job, name]
    if re.search(r"(?i)\.\s*(?:resgen|resusd|etsolver|etsolve|etalg)\b", job["source"]):
        tag.append("model-times")
    payload = json.dumps(tag, sort_keys=True).encode()
    return hashlib.sha256(payload).hexdigest()


def cache_suffix(job, trusted, work):
    """Keep distinct host environments separate without changing input IDs."""
    if not trusted:
        return ".gz"
    source = job["source"].lower()
    if "%gams.scrdir%" in source:
        # Even individual components can be visible in the spelling map.
        label = hashlib.sha256(os.fsencode(work.resolve())).hexdigest()[:16]
        return f".scratch-{label}.trusted.gz"
    if re.search(r"\bexec(?:ute)?\.async\b", source):
        return ".pids.trusted.gz"
    return ".trusted.gz"


def reference(job, name, args, folder):
    REFERENCE.check_cache(args.work)
    trusted = (
        not folder and args.trust_fixtures and job.get("options", {}).get("allow_exec")
    )
    suffix = cache_suffix(job, trusted, args.work)
    if not folder and re.search(
        r"(?i)\b(?:solvelink|readycollect|handle(?:collect|status|submit)|execute_loadhandle)\b",
        job["source"],
    ):
        suffix = ".grid" + suffix
    cache = args.work / "oracle" / (cache_key(job, name) + suffix)
    if args.refresh or not cache.exists():
        if getattr(args, "skip_uncaptured", False):
            return {"failure": "observation not yet recorded"}, 0
        obs, secs = attempt(job, "python", args, folder)
        tmp = cache.with_suffix(".new")
        with gzip.open(tmp, "wt", compresslevel=2) as f:
            json.dump([obs, secs], f)
        tmp.replace(cache)
        return obs, secs
    with gzip.open(cache, "rt") as f:
        return json.load(f)


def private_reference(folder, out):
    """Skip materializing huge snapshots only when no comparison is possible."""
    cache = folder.parent / "expected.gz"
    if "before" not in out and ("unsupported" in out or "failure" in out):
        timing = folder.parent / "seconds"
        if timing.is_file():
            return {}, float(timing.read_text())
        with gzip.open(cache) as stream:
            stream.seek(-64, 2)
            seconds = float(stream.read().rsplit(b",", 1)[1].rstrip(b"]"))
        timing.write_text(str(seconds))
        return {}, seconds
    with gzip.open(cache, "rt") as stream:
        text = stream.read()
    ref, seconds = snapshots.loads(text, [out, None])
    return ref, seconds


def metrics(ref, out, observed, work):
    first = before_solve(ref, out)
    user, reason = equivalence.classify(ref, out, work, first)
    observed.update(
        before_difference=first, claims=audit(ref, out), user=user, user_reason=reason
    )


def with_files(ref, again):
    """Take the files of a repeated reference run whose bytes cannot recur.

    A workbook contains the time of writing. Everything else that the two
    runs observed has to be identical, including all other files.
    """
    old, new = ref.get("files", {}), again.get("files", {})
    fixed = [{k: v for k, v in run.items() if k != "files"} for run in (ref, again)]
    if (
        diff(*fixed)
        or old.keys() != new.keys()
        or any(
            old[name] != new[name] and not name.lower().endswith((".xlsx", ".xlsm"))
            for name in old
        )
    ):
        return ref
    return {**ref, "files": new}


def verify_other_optimum(job, folder, args, ref, candidate):
    if job.get("options", {}).get("allow_exec"):
        return False
    # This run serves only as an independent certificate. The candidate
    # vector is checked after the reference solver has returned.
    data = {
        "source": job["source"],
        "options": job.get("options", {}),
        "verify_alternative": candidate,
    }
    with isolated(job, folder, args.work):
        result, _ = reference_worker(data, args.timeout)
    return bool(
        result.get("alternative_verified")
        and not diff(result["before"], ref["before"])
        and not diff(result["solves"], ref["solves"])
    )


def contradicts(entry):
    """Whether Rust confirms something else than an answer known without the reference."""
    analytic = (entry.get("analytic") or {}).get("rust")
    known = (entry.get("known") or {}).get("rust") or {}
    return analytic == "wrong" or known.get("elsewhere", 0) > 0


def summary_row(group, observations):
    results = Counter()
    compared = matches = audited = wrong = measured = users = alternate = 0
    for entry in observations:
        results[entry["status"]] += 1
        if entry.get("user"):
            measured += 1
            users += entry["user"] == "equal"
            alternate += entry["user"] == "alternate"
        if entry.get("claims") is not None:
            audited += 1
            wrong += bool(entry["claims"]["wrong"])
        snapshot = entry.get("before_difference")
        if snapshot is not None:
            compared += 1
            matches += snapshot == ""
    return [
        group,
        sum(results.values()),
        results["equal"],
        results["different"],
        results["unsupported"],
        users if measured == sum(results.values()) else "—",
        alternate if measured == sum(results.values()) else "—",
        f"{wrong}/{audited}" if audited else "—",
        f"{matches}/{compared}" if compared else "—",
    ]


def public_baseline(full, recheck):
    """Match a new sample against exactly the same jobs in the earlier run."""
    previous = {entry["key"]: entry for entry in full}
    keys = [entry["key"] for entry in recheck]
    if not keys or len(set(keys)) != len(keys) or len(previous) != len(full):
        raise ValueError("Empty public recheck or duplicate observation key")
    if not previous:
        return []
    if any(key not in previous for key in keys):
        raise ValueError("Public recheck does not match the recorded corpus")
    return [previous[key] for key in keys]


def report(work):
    fallback = {}
    rows = []
    issues = []
    steel_results = work / "steel.jsonl"
    comparison = (
        steel.note(list(map(json.loads, steel_results.read_text().splitlines())))
        if steel_results.exists()
        else ""
    )
    flow = work / "manage.jsonl"
    integrated = False
    if flow.exists():
        records = list(map(json.loads, flow.read_text().splitlines()))
        integrated = bool(records) and all(r.get("integrated") for r in records)
    manage_note = (
        "MANAGE counts the source invocations of a complete workflow. Later steps\n"
        "consume Rust-generated files. The comparison supplies the same external\n"
        "clock and memory readings, scratch name and workbook clock to each side.\n"
        if integrated
        else "MANAGE counts source invocations replayed with captured inputs. These are\n"
        "intermediate checks. An end-to-end run must produce its own inputs for later steps.\n"
    )
    groups = list(GROUPS)
    if (work / "public-recheck.jsonl").exists():
        groups.insert(groups.index("public") + 1, "public recheck")
    public_run = []
    public_note = ""
    review_note = ""
    ordinary_note = ""
    cge_note = ""
    for group in groups:
        path = work / (group.replace(" ", "-") + ".jsonl")
        if path.exists():
            with path.open() as stream:
                data = list(map(json.loads, stream))
                row = summary_row(group, data)
                if group == "random-review":
                    checks = [r["analytic"] for r in data if "analytic" in r]
                    review_note = (
                        "The separate random-review series covers changing domains, $onUni,\n"
                        "tuple filters, text, control flow, cancellation, circular shifts and\n"
                        "computed subscripts. For the cancellation cases the exact maximum\n"
                        "is known from the sign of a perturbation. The independent check\n"
                        f"found {sum(c['python'] == 'wrong' for c in checks)} incorrect Python and "
                        f"{sum(c['rust'] == 'wrong' for c in checks)} incorrect Rust verdicts in {len(checks)} cases.\n"
                        "Withholding a Python verdict still counts as a comparison difference.\n"
                    )
                if group == "ordinary":
                    ordinary_note = (
                        f"In {sum(r.get('confirmed', False) for r in data)} ordinary programs only Rust states a verdict. Python confirms\n"
                        "each of them once the conditions of the model are computed beforehand\n"
                        "as data, or without a gap. These are not flagged as claims.\n"
                    )
                if group == "cge":
                    cge_note = cge_models.note(data)
                if group == "public":
                    public_run = data
                if group == "public recheck":
                    earlier = public_baseline(public_run, data)
                    public_note = "The public recheck covers a selected subset.\n"
                    if earlier:
                        prior = summary_row(group, earlier)
                        public_note += (
                            f"On these same {prior[1]} inputs the full public run had {prior[2]} original\n"
                            f"matches and {prior[5]} user matches. Fallback counts use the full run\n"
                            "and exclude the overlapping recheck.\n"
                        )
                if group != "public recheck" or not public_run:
                    gaps.count(group, data, fallback)
                for r in data:
                    claims = r.get("claims") or {}
                    if not any(claims.values()):
                        continue
                    key = {
                        "tests": r["name"].rsplit(".", 1)[-1],
                        "random": r["name"],
                        "random-review": r["name"],
                        "manage": "private invocation",
                    }.get(group, r.get("key", "")[:12])
                    for k, label in [
                        ("wrong", "confirmed only here"),
                        ("incumbents", "unconfirmed incumbent"),
                        ("stronger", "global vs local"),
                        ("negative", "unconfirmed infeasible or unbounded"),
                    ]:
                        if claims.get(k):
                            detail = (
                                ""
                                if group == "manage"
                                else " at solve " + ", ".join(map(str, claims[k]))
                            )
                            issues.append(f"- {group} `{key}` {label}{detail}")
        else:
            row = [group] + ["—"] * 8
        rows.append("| " + " | ".join(map(str, row)) + " |")
    # The verdicts on remaining differences are written by hand.
    table = ROOT / "crates/PARITY.md"
    _, heading, verdicts = table.read_text().partition("\n## Remaining differences\n")
    table.write_text(
        f"""# Engine parity against OpenGAMS {REFERENCE.version}

| Source | Programs | Equal (exact) | Different | Unsupported or unmeasured | Equal for users | Other optimum | Confirmed only here / audited | Exact before solve |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
"""
        + "\n".join(rows)
        + """

The first three outcome columns preserve the original comparison. This
requires exact pre-solve values and diagnostics, with the original 1e-6
relative tolerance after a solve. The user comparison is independent.
It requires identical pre-solve bits, model and solve status and verification
verdict. After a solve each value must agree within 1e-8 relative or 1e-10
absolute, including displays and generated data. Measured resource use,
iterations, the sign of a post-solve zero and GDX compression are ignored.
Sparse GDX parameter values after a solve use the implicit zero for an
omitted finite nonzero entry. Shared key order, explicit zero records,
special values, UELs, symbol metadata and acronyms remain checked.
Only reviewed equivalent diagnostics can differ in wording. Missing file
evidence cannot turn a difference into a match. A distinct optimum needs
independent verification on the Python problem at the same objective.
It never counts toward either equality total.

The listings group also compares the entire rendered text, including
spaces, page breaks, equation previews, solve summaries and diagnostics.
Both listings receive the same solver clock readings.

For parallel solves the harness also records when each worker's completion
first became visible to the model. Rust still solves every submitted
problem and checks the result itself. The recorded schedule can delay a
poll or make it wait, never mark a job successful. Host process numbers
are recorded separately. Only trusted fixtures can launch processes.

The last column counts identical states immediately before the first
solve, over jobs where both runs supplied that snapshot. It includes
partial runs. Only complete observations can count as equal. A dash means
there is no comparison in that cell.

An equal refusal matches the diagnostic,
including its class, message, original position and include chain. A Rust
feature gap never counts as a matching refusal. Crashes are differences.
An unavailable reference, timeout or job requiring external execution stays
unmeasured. See [STATUS.md](STATUS.md) for reproduction and coverage limits.

Two known diagnostic and language differences remain visible to the
comparator. Rust reports the origin of malformed embedded values where
Python can return line 0. Rust's `sameas('a','a ')` ignores the trailing
blank and returns 1. Python returns 0.

Since 0.8.0 new language features are only in the Rust engine, which
follows the public GAMS documentation where Python 0.7.3 does not. A
comparison with Python 0.7.3 therefore shows these intended differences:

- Equations in which every variable cancels are left out of the model.
- The whole program is checked before its first statement runs, so a mistake
  in a branch that never runs is an error, and an error can come earlier.
- Fixed variables end at their fixed value, now in both engines.
- `.scale` of a discrete variable is an error, and so is `not` of NA or UNDF.
- Error messages that say what to write instead, and more notices.
- Functions, solver names, call options and `ifthen` with variables in its
  condition that Python refuses or ignores.

Tests are distinct source jobs recorded during discovery. Tutorials count
runnable GAMS blocks. The steel row repeats one program from the public
corpus, with 29 scenarios in that job. Random cases use seeds starting at 0.
The models group holds programs of an economist, small programs for single
faults, statements without a semicolon and random variations with typing
mistakes. Most of its programs with an error were written to be refused.
The ordinary group holds generated models with computed data, such as shares
and changes of units. No check may cost one of them its verdict.
"""
        + public_note
        + review_note
        + ordinary_note
        + cge_note
        + comparison
        + manage_note
        + gaps.note(fallback)
        + "\n## Solve claims\n\n"
        + "The audit includes completed solves before a later failure. The table counts\n"
        + "programs claiming an optimum or solved system without corresponding reference\n"
        + "confirmation, over jobs with observations on both sides. Such a claim can be\n"
        + "right: the reference withholds some correct answers. A timeout can hide\n"
        + "earlier results. The list also flags stronger claims, new\n"
        + "incumbents and infeasible or unbounded verdicts that only Rust states.\n\n"
        + ("\n".join(issues) if issues else "No flags in the audited observations.")
        + "\n"
        + heading
        + verdicts
    )


def measure(group, args, item):
    """Replay and compare one input. Returns None when it is not selected."""
    name, job, folder = item
    private = group == "manage"
    search = name if private else name + "\n" + job["source"]
    if args.only and not re.search(args.only, search):
        return None
    key = cache_key(job, name)
    if private:
        if args.refresh:
            raise SystemExit("Use manage_capture.py to refresh private inputs")
        out, et = (
            ({"unsupported": {}}, 0)
            if args.oracle_only
            else attempt(job, "rust", args, folder)
        )
        ref, rt = private_reference(folder, out)
    else:
        ref, rt = reference(job, name, args, folder)
    if args.oracle_only:
        return {
            "oracle": "failures" if "failure" in ref else "reference",
            "reference": rt,
        }
    published = {} if group == "steel" else None
    if not private and args.skip_uncaptured and "failure" in ref:
        out, et = {}, 0
    elif not private:
        for inputs in ("system_inputs", "solve_times"):
            if inputs in ref:
                job = dict(job, **{inputs: ref.pop(inputs)})
        out, et = attempt(job, "rust", args, folder, published)
    status, why = classify(ref, out)
    entry = {
        "name": name,
        "key": key,
        "status": status,
        "reason": why,
        "reference": rt,
        "engine": et,
        "reference_error": ref.get("error", {}).get("kind"),
        "oracle_failure": ref.get("failure"),
    }
    if group == "cge":
        entry["known"] = {
            "python": cge_models.outcome(ref),
            "rust": cge_models.outcome(out),
        }
    metrics(ref, out, entry, args.work)
    if group == "random-review" and (analytic := check_cancellation(name, ref, out)):
        entry["analytic"] = analytic
        if (
            analytic["rust"] == "wrong"
            and entry["claims"] is not None
            and 1 not in entry["claims"]["wrong"]
        ):
            entry["claims"]["wrong"].append(1)
    if (
        group == "ordinary"
        and entry["claims"]
        and any(entry["claims"].values())
        and name.split(".")[0] in ordinary_linear.SHAPES
    ):
        # The reference withholds some of these. Ask it about the same model
        # in another form, so that only claims without a proof are flagged.
        again, _ = attempt({"source": ordinary_linear.restated(name)}, "python", args)
        outcome = ordinary_linear.outcome
        if "solves" in again and ordinary_linear.confirmed(
            outcome(again), outcome(out)
        ):
            entry["claims"] = {kind: [] for kind in entry["claims"]}
            entry["confirmed"] = True
    if not private and entry["user_reason"] == "output bytes unavailable":
        # Legacy caches store just hashes. Replay without
        # replacing the original observation or timings.
        again, _ = attempt(job, "python", args, folder)
        metrics(with_files(ref, again), out, entry, args.work)
    if not private and entry["user"] == "different":
        candidate = equivalence.alternate_candidate(
            ref, out, entry["before_difference"]
        )
        if candidate and verify_other_optimum(job, folder, args, ref, candidate):
            entry["user"] = "alternate"
    if published:
        entry["published"] = published
        entry["same_csv"] = (
            ref.get("files", {}).get("gams/results.csv")
            == out["files"]["gams/results.csv"]
        )
    if private:
        entry = {
            k: entry[k]
            for k in (
                "name",
                "status",
                "reference",
                "engine",
                "before_difference",
                "claims",
                "user",
            )
        }
        if entry["before_difference"]:
            entry["before_difference"] = "different"
        why = ""
    claims = entry["claims"]
    if private and claims is not None:
        entry["claims"] = {k: len(v) for k, v in claims.items()}
    if claims and any(claims.values()):
        print(name, "check claims", entry["claims"], flush=True)
    if args.verbose and (status != "equal" or args.verbose > 1):
        print(name, status, why, flush=True)
    if args.verbose and not private and entry["user"] == "different":
        print(name, "user difference", entry["user_reason"], flush=True)
    if args.verbose > 1 and not private:
        print(job["source"], "\nPython", ref, "\nRust", out)
    return entry


def measure_selected(n):
    return measure(*selection[:2], selection[2][n])


def select(*chosen):
    global selection
    selection = chosen


def measurements(group, args, items):
    """Keep the input order, so reports do not depend on the worker count."""
    if args.jobs == 1:
        for item in items:
            yield measure(group, args, item)
        return
    # Forked workers share the inputs. Each owns one engine process and
    # its own watchdog, and every job has a directory of its own.
    with ProcessPoolExecutor(
        args.jobs, multiprocessing.get_context("fork"), select, (group, args, items)
    ) as pool:
        yield from pool.map(measure_selected, range(len(items)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("groups", nargs="+", choices=GROUPS)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--bin", type=Path, default=ROOT / "target/release/ogrun")
    parser.add_argument("--cache", type=Path)
    parser.add_argument(
        "--public-recheck",
        type=Path,
        help="read one pinned repository name per line and save a separate public row",
    )
    parser.add_argument("--count", type=int, default=5000)
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--timeout", type=float, default=60)
    parser.add_argument(
        "--trust-model",
        action="store_true",
        help="allow embedded code in the private MANAGE project only",
    )
    parser.add_argument(
        "--trust-fixtures",
        action="store_true",
        help="allow external code in local test and tutorial fixtures only",
    )
    evidence = parser.add_mutually_exclusive_group()
    evidence.add_argument("--refresh", action="store_true")
    evidence.add_argument(
        "--skip-uncaptured",
        action="store_true",
        help="count missing reference observations as unmeasured while another capture runs",
    )
    parser.add_argument("--oracle-only", action="store_true")
    parser.add_argument(
        "--only", help="regex on the case name or source, no report update"
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=1,
        help="inputs replayed at the same time, use 1 to measure times",
    )
    parser.add_argument("--report", action="store_true")
    parser.add_argument("--verbose", "-v", action="count", default=0)
    args = parser.parse_args()
    args.bin = args.bin.resolve()
    args.work = args.work.resolve()
    if args.jobs < 1:
        parser.error("--jobs needs at least one worker")
    if not args.oracle_only and not os.access(args.bin, os.X_OK):
        parser.error(f"build the engine first, or name it with --bin: {args.bin}")
    if args.public_recheck is not None:
        if "public" not in args.groups:
            parser.error("--public-recheck requires the public group")
        args.public_recheck = set(args.public_recheck.read_text().splitlines())
    if any(args.work.is_relative_to(root) for root in (ROOT, REFERENCE.root)):
        parser.error("keep inputs and observations outside the checkout and reference")
    try:
        REFERENCE.check_cache(args.work)
    except ValueError as exc:
        parser.error(str(exc))
    for group in args.groups:
        items = list(cases(group, args))
        if not items:
            print(group, "no inputs")
            continue
        path = args.work / (group + ".jsonl")
        if group == "public" and args.public_recheck is not None:
            if path.exists():
                with path.open() as stream:
                    public_baseline(
                        list(map(json.loads, stream)),
                        [{"key": cache_key(j, n)} for n, j, _ in items],
                    )
            path = args.work / "public-recheck.jsonl"
        stats = Counter()
        users = Counter()
        audited = wrong = against = 0
        start = time.perf_counter()
        seconds = [0.0, 0.0]
        print(group, len(items), "jobs", flush=True)
        save = not args.only and not args.oracle_only and not args.start
        with tempfile.NamedTemporaryFile(
            mode="w", dir=args.work, prefix=group + "-", delete=not save
        ) as log:
            for entry in measurements(group, args, items):
                if entry is None:
                    continue
                seconds[0] += entry["reference"]
                if args.oracle_only:
                    stats[entry["oracle"]] += 1
                    continue
                seconds[1] += entry["engine"]
                stats[entry["status"]] += 1
                users[entry["user"]] += 1
                if entry["claims"] is not None:
                    audited += 1
                    wrong += bool(entry["claims"]["wrong"])
                against += contradicts(entry)
                print(json.dumps(entry), file=log, flush=True)
        if users:
            print(
                group,
                "user",
                dict(users),
                f"confirmed only here {wrong}/{audited}, against a known answer {against}",
                flush=True,
            )
        print(
            group,
            dict(stats),
            f"Python {seconds[0]:.3f}s | Rust {seconds[1]:.3f}s | sweep wall {time.perf_counter() - start:.3f}s",
            flush=True,
        )
        if save:
            Path(log.name).replace(path)
            if args.report:
                report(args.work)


if __name__ == "__main__":
    main()
