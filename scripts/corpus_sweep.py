#!/usr/bin/env python3
"""Run OpenGAMS over public, permissively licensed GAMS models and rank what stops them.

    python3 -I scripts/corpus_sweep.py --cache DIR [--json out.json] [--markdown out.md] [--only TEXT]

The models are downloaded at pinned commits into ``--cache`` (never into this repository) and unpacked
into a temporary directory for every sweep. Nothing is redistributed: only repository names, commits and
error counts are reported. Copies of GAMS Model Library files, which are not covered by the licence of the
repository they were copied to, are recognised by their ``SEQ=`` title and left out. External commands stay
disabled. Programs of one folder, below which they may write, run one after another, so that the result does
not depend on timing.
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parent.parent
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


def slug(repo: str, commit: str) -> str:
    return f"{repo.replace('/', '__')}@{commit[:10]}"


def git(folder: Path, *args: str, data: bytes = b"") -> bytes:
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run(["git", "-C", str(folder), *args], input=data, stdout=subprocess.PIPE, check=True, env=env).stdout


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
    texts = {p: p.read_text(encoding="utf-8", errors="replace")
             for p in sorted(folder.rglob("*")) if p.suffix.lower() in (".gms", ".inc")}
    included = {Path(name.replace("\\", "/")).stem.lower() for text in texts.values() for name in _INCLUDE.findall(text)}
    programs = [p for p in texts if p.suffix.lower() == ".gms" and p.stem.lower() not in included]
    own = [p for p in programs if not _LIBRARY.search(texts[p][:2000])]
    return own, len(programs) - len(own)


# ---------------------------------------------------------------------------
# One program, in a process of its own
# ---------------------------------------------------------------------------


def check(path: str) -> dict[str, Any]:
    """How far one program gets. Parsing goes on after an error, to find every kind of syntax problem."""
    from opengams import run_gams
    from opengams.errors import OpenGAMSError
    from opengams.lang.lexer import preprocess_gams, tokenize
    from opengams.lang.parser import GAMSParser, _reject_unsupported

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
            return {"stage": stage, "errors": [], "solves": [str(s.result.model_status) for s in context.solves]}
    except (OpenGAMSError, RecursionError) as exc:
        errors.append(str(exc) or type(exc).__name__)
    except Exception as exc:  # a crash of OpenGAMS is a finding, too
        errors.append(f"CRASH {type(exc).__name__}: {exc}")
    return {"stage": stage, "errors": errors}


def run_file(path: Path, limit: float) -> dict[str, Any]:
    try:
        done = subprocess.run([sys.executable, "-I", __file__, "--check", str(path)], cwd=path.parent, timeout=limit,
                              capture_output=True, text=True, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as late:
        lines = (late.stdout or b"").decode().splitlines()
        return json.loads(lines[-1]) if lines else {"stage": "run", "errors": ["time limit of the sweep"]}
    lines = done.stdout.splitlines()
    if done.returncode or not lines:
        return {"stage": "run", "errors": [f"CRASH exit code {done.returncode}: {done.stderr[-300:]}"]}
    return json.loads(lines[-1])


# ---------------------------------------------------------------------------
# Report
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


def report(results: Iterable[dict[str, Any]], skipped: int) -> str:
    results = list(results)
    reached = collections.Counter(r["stage"] for r in results)
    lines = [f"Programs: {len(results)} from {len({r['repo'] for r in results})} repositories "
             f"({skipped} GAMS Model Library copies left out)", "", "| Outcome | Programs |", "|---|---:|"]
    lines += [f"| {OUTCOMES.get(s, 'stops in ' + s)} | {reached[s]} |" for s in reversed(STAGES)]
    seen: dict[str, tuple[set[str], set[str]]] = collections.defaultdict(lambda: (set(), set()))
    for r in results:
        for message in r["errors"]:
            files, repos = seen[category(message)]
            files.add(r["file"])
            repos.add(r["repo"])
    lines += ["", "| Rank | Category | Programs | Repositories |", "|---:|---|---:|---:|"]
    ranked = sorted(seen.items(), key=lambda kv: (-len(kv[1][1]), -len(kv[1][0]), kv[0]))
    lines += [f"| {n} | {name.replace('|', chr(92) + '|')} | {len(f)} | {len(r)} |"
              for n, (name, (f, r)) in enumerate(ranked, 1)]
    return "\n".join(lines) + "\n"


def sweep(repo: str, folder: Path, programs: list[Path], limit: float) -> list[dict[str, Any]]:
    results = []
    for path in programs:
        start = time.monotonic()
        result = {"repo": repo, "file": f"{repo}/{path.relative_to(folder)}", **run_file(path, limit)}
        results.append(result | {"seconds": round(time.monotonic() - start, 1)})
    return results


def main() -> None:
    cli = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    cli.add_argument("--cache", type=Path, help="folder for the downloads, outside this repository")
    cli.add_argument("--json", type=Path)
    cli.add_argument("--markdown", type=Path)
    cli.add_argument("--only", default="", help="sweep only repositories whose name contains this text")
    cli.add_argument("--jobs", type=int, default=4)
    cli.add_argument("--limit", type=float, default=5.0, help="seconds for one program")
    cli.add_argument("--check", metavar="FILE", help=argparse.SUPPRESS)
    args = cli.parse_args()
    if args.check:
        print("\n" + json.dumps(check(args.check)))
        return
    if args.cache is None or args.cache.resolve().is_relative_to(ROOT):
        cli.error("--cache must name a folder outside this repository: the models are not ours to commit")
    args.cache.mkdir(parents=True, exist_ok=True)
    chosen = [entry for entry in CORPUS if args.only.lower() in entry[0].lower()]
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
    text = report(results, sum(skipped for _, skipped in found.values()))
    if args.json:
        args.json.write_text(json.dumps(results, indent=1))
    if args.markdown:
        args.markdown.write_text(text)
    print(text)


if __name__ == "__main__":
    main()
