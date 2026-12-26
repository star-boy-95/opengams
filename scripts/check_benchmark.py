"""Check synthetic wall time against a baseline using paired runs."""

import argparse
import json
import math
import os
from pathlib import Path
from statistics import median
import subprocess
import sys


LIMIT = 1.20
PAIRS = 5
HARNESS = Path(__file__).resolve().with_name("profile_run.py")


def profile(tree: Path, output: Path) -> float:
    report = output.with_suffix(".json")
    report.unlink(missing_ok=True)
    subprocess.run(
        [
            sys.executable, str(HARNESS), "--synthetic",
            "--json-out", str(report),
            "--markdown-out", str(output.with_suffix(".md")),
        ],
        cwd=HARNESS.parent.parent,
        env={**os.environ, "PYTHONPATH": str(tree.resolve())},
        check=True,
        stdout=sys.stderr,
    )
    data = json.loads(report.read_text(encoding="utf-8"))
    seconds = data.get("wall_seconds") if isinstance(data, dict) else None
    if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0:
        raise ValueError(f"{report}: wall_seconds must be a finite positive number")
    if data.get("opengams_path") != str(tree.resolve() / "opengams" / "__init__.py"):
        raise ValueError(f"{report}: expected OpenGAMS from {tree}, got {data.get('opengams_path')}")
    if data.get("solvers") != {"ipopt": 3}:
        raise ValueError(f"{report}: expected three IPOPT solves, got {data.get('solvers')}")
    return seconds


def check(baseline: Path, candidate: Path, output: Path) -> int:
    output.mkdir(parents=True, exist_ok=True)
    trees = {"baseline": baseline, "candidate": candidate}
    for name, tree in trees.items():
        profile(tree, output / f"synthetic-warmup-{name}")

    print("## Synthetic timing vs the v0.4.x baseline", flush=True)
    for batch in range(2):
        ratios = []
        for pair in range(PAIRS):
            order = tuple(trees)
            if (batch + pair) % 2:
                order = order[::-1]
            times = {
                name: profile(trees[name], output / f"synthetic-{batch + 1}-{pair + 1}-{name}")
                for name in order
            }
            ratio = times["candidate"] / times["baseline"]
            if not math.isfinite(ratio):
                raise ValueError("Candidate-to-baseline timing ratio is not finite")
            ratios.append(ratio)
        slowdown = median(ratios)
        print(f"\nBatch {batch + 1} median paired slowdown: {slowdown - 1:+.2%}", flush=True)
        if slowdown <= LIMIT:
            print("\nPassed synthetic timing gate.")
            return 0
    print("\nFailed synthetic timing gate: both medians exceeded 20%.")
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        return check(args.baseline.resolve(), args.candidate.resolve(), args.output.resolve())
    except (OSError, OverflowError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"\nSynthetic benchmark error: {exc}", flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
