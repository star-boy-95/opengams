"""The README and the guides, tried out as a reader would.

- Every link to a file of this repository, with its ``#anchor``, must exist.
- Every ``opengams`` command in a ``bash`` block must be one that the program accepts.
- On the pages in ``RUN_PAGES`` the blocks are also run, in order, in one empty folder per page:
  ``python`` blocks, and all commands except those in ``PARSE_ONLY``. A ``text`` block shows output
  of the block before it, so each of its lines must occur there. A ``gams`` block after a sentence
  that ends in "as `name.gms`" is saved under that name.

The other code in the tutorials is run by ``test_tutorials.py``.
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from opengams import _backend, run_gams
from opengams.cli import build_parser

REPO = Path(__file__).resolve().parent.parent
PAGES = sorted([*REPO.glob("*.md"), *REPO.glob("docs/**/*.md"), *REPO.glob("packages/*/README.md")])
RUN_PAGES = [REPO / "README.md", REPO / "docs/GETTING_STARTED.md", REPO / "docs/tutorials/01_gms_scenarios.md"]
# They start a server, download a model, or depend on what is installed.
PARSE_ONLY = {"studio", "manage", "doctor"}

_BLOCK = re.compile(r"^( *)```(\w*)\n(.*?)^ *```", re.DOTALL | re.MULTILINE)
_SAVED_AS = re.compile(r"\bas `([\w.-]+\.gms)`[^`]*\Z")
_OWN_URL = "https://github.com/star-boy-95/opengams/blob/main/"


def blocks(page: Path) -> list[tuple[str, str, str]]:
    """``(language, code, text before the block)`` of every code block."""
    text = page.read_text(encoding="utf-8")
    return [(m[2], m[3], text[max(0, m.start() - 300):m.start()]) for m in _BLOCK.finditer(text)]


def commands(code: str) -> list[list[str]]:
    lines = code.replace("\\\n", " ").splitlines()
    return [shlex.split(line, comments=True)[1:] for line in lines if line.lstrip().startswith("opengams ")]


def anchors(page: Path) -> set[str]:
    """The anchors that GitHub gives the headings of a page."""
    text = re.sub(r"^ *```.*?^ *```", "", page.read_text(encoding="utf-8"), flags=re.DOTALL | re.MULTILINE)
    seen: Counter[str] = Counter()
    found = set()
    for heading in re.findall(r"^#+ +(.*)$", text, flags=re.MULTILINE):
        heading = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)
        slug = re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")
        found.add(f"{slug}-{seen[slug]}" if seen[slug] else slug)
        seen[slug] += 1
    return found


def run(args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": str(REPO), "PYTHONIOENCODING": "utf-8"}
    return subprocess.run([sys.executable, *args], cwd=cwd, env=env, capture_output=True, encoding="utf-8", timeout=120)


class DocExamplesTests(unittest.TestCase):
    def test_links_to_this_repository(self) -> None:
        for page in PAGES:
            for link in re.findall(r"\]\(([^)\s]+)\)", page.read_text(encoding="utf-8")):
                base, target = (REPO, link[len(_OWN_URL):]) if link.startswith(_OWN_URL) else (page.parent, link)
                if re.match(r"[a-z]+:", target):
                    continue
                name, _, anchor = target.partition("#")
                path = (base / name).resolve() if name else page
                with self.subTest(page=page.relative_to(REPO).as_posix(), link=link):
                    self.assertTrue(path.exists(), "no such file")
                    if anchor and path.suffix == ".md":
                        self.assertIn(anchor, anchors(path))

    def test_commands_are_accepted(self) -> None:
        count = 0
        for page in PAGES:
            for language, code, _ in blocks(page):
                for args in commands(code) if language == "bash" else []:
                    count += 1
                    if ">" in args:
                        args = args[:args.index(">")]
                    with self.subTest(page=page.relative_to(REPO).as_posix(), command=" ".join(args)):
                        errors = io.StringIO()
                        try:
                            with contextlib.redirect_stderr(errors), contextlib.redirect_stdout(io.StringIO()):
                                build_parser().parse_args(args)
                        except SystemExit as exc:
                            self.assertEqual(exc.code, 0, errors.getvalue())
        self.assertGreater(count, 30)

    def test_examples_run(self) -> None:
        for page in RUN_PAGES:
            with tempfile.TemporaryDirectory() as folder:
                output = ""
                for language, code, before in blocks(page):
                    with self.subTest(page=page.relative_to(REPO).as_posix(), code=code):
                        if language == "gams" and (name := _SAVED_AS.search(before)):
                            (Path(folder) / name[1]).write_text(code, encoding="utf-8")
                        elif language == "python":
                            done = run(["-c", code], folder)
                            output = done.stdout
                            self.assertEqual(done.returncode, 0, done.stderr)
                        elif language == "bash":
                            output = ""
                            for args in commands(code):
                                if args[0] not in PARSE_ONLY:
                                    output += self.run_command(args, folder)
                        elif language == "text":
                            shown = " ".join(output.split())
                            for line in code.splitlines():
                                self.assertIn(" ".join(line.split()), shown)

    def test_examples_of_the_feature_list(self) -> None:
        text = (REPO / "docs/FEATURE_SUPPORT.md").read_text(encoding="utf-8")
        for heading, shown in (("### Levels after a solve", 2.0), ("### Programs that OpenGAMS replaces", 0.5)):
            if shown == 0.5 and _backend.select()[1] is None:
                continue  # only the Rust engine inverts a matrix
            with self.subTest(heading):
                ctx = run_gams(text.split(heading)[1].split("```gams")[1].split("```")[0])
                values = ctx.vars["x"].level if shown == 2.0 else ctx.params["inva"].values
                self.assertEqual(list(values.values()), [shown])
                if shown == 2.0:
                    self.assertEqual(ctx.solves[-1].result.model_status, 4)
                    self.assertEqual(list(ctx.params["nextyear"].values.values()), [6.0])

    def test_the_example_for_a_missing_price(self) -> None:
        text = (REPO / "docs/FEATURE_SUPPORT.md").read_text(encoding="utf-8")
        source = text.split("**Missing values in conditions.**")[1].split("```gams")[1].split("```")[0]
        for price, high in (("NA", 0), ("UNDF", 0), ("0", 0), ("4", 0), ("7", 1)):
            with self.subTest(price):
                ctx = run_gams("$onUndf\n" + source.replace("/ NA /", f"/ {price} /"))
                self.assertEqual(float(ctx.params["high"].values.get((), 0)), high)

    def run_command(self, args: list[str], folder: str) -> str:
        target = None
        if ">" in args:
            args, target = args[:args.index(">")], args[args.index(">") + 1]
        done = run(["-m", "opengams", *args], folder)
        self.assertEqual(done.returncode, 0, f"opengams {' '.join(args)}\n{done.stderr}")
        if target:
            (Path(folder) / target).write_text(done.stdout, encoding="utf-8")
        return done.stdout


if __name__ == "__main__":
    unittest.main()
