"""Executable verification suite for all worked tutorials in docs/tutorials/*.md.

Parses every runnable ``python`` and ``gams`` fenced code block in ``docs/tutorials/``,
executes each block inside an isolated ``TemporaryDirectory`` with zero optional
dependencies, and asserts expected statuses, numeric results, and generated artifacts.
"""

from __future__ import annotations

import contextlib
import csv
import io
import os
import re
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from opengams import ModelStatus, SolveStatus, run_gams
from opengams.gdx.binary import is_gdx

REPO_ROOT = Path(__file__).resolve().parent.parent
TUTORIALS_DIR = REPO_ROOT / "docs" / "tutorials"

EXPECTED_TUTORIAL_FILES = [
    "README.md",
    "01_gms_scenarios.md",
    "02_opengamspy.md",
    "03_gdx_ogdx_connect.md",
    "04_mcp_equilibrium.md",
    "05_small_cge.md",
]

_FENCE_RE = re.compile(
    r"(?:<!--\s*tutorial:(?P<meta>[^>]*?)-->\s*\n)?```(?P<lang>python|gams|gms)\n(?P<body>.*?)```",
    re.DOTALL,
)
_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)#]+)(?:#[^)]*)?\)")


@dataclass(frozen=True)
class CodeBlock:
    file: Path
    index: int
    lang: str
    code: str
    allow_exec: bool = False


def extract_code_blocks(md_path: Path) -> list[CodeBlock]:
    """Extract all runnable ``python`` and ``gams`` fenced code blocks from a Markdown file."""
    text = md_path.read_text(encoding="utf-8")
    blocks: list[CodeBlock] = []
    for idx, match in enumerate(_FENCE_RE.finditer(text), start=1):
        meta = (match.group("meta") or "").lower()
        if "skip" in meta:
            continue
        lang = match.group("lang").lower()
        if lang == "gms":
            lang = "gams"
        allow_exec = "allow_exec=true" in meta
        blocks.append(
            CodeBlock(
                file=md_path,
                index=idx,
                lang=lang,
                code=match.group("body"),
                allow_exec=allow_exec,
            )
        )
    return blocks


def run_python_block(code: str, cwd: Path) -> tuple[dict[str, Any], str]:
    """Execute a tutorial Python snippet in an isolated namespace and working directory."""
    buf = io.StringIO()
    namespace: dict[str, Any] = {"__name__": "__main__"}
    old_cwd = os.getcwd()
    try:
        os.chdir(cwd)
        with contextlib.redirect_stdout(buf):
            exec(compile(code, "<tutorial>", "exec"), namespace)
    finally:
        os.chdir(old_cwd)
    return namespace, buf.getvalue()


class TutorialDocsAndLinksTests(unittest.TestCase):
    def test_expected_tutorial_files_exist(self) -> None:
        for name in EXPECTED_TUTORIAL_FILES:
            path = TUTORIALS_DIR / name
            self.assertTrue(path.is_file(), f"Missing tutorial file: {path}")

    def test_relative_links_resolve(self) -> None:
        for md_path in sorted(TUTORIALS_DIR.glob("*.md")):
            text = md_path.read_text(encoding="utf-8")
            for target in _LINK_RE.findall(text):
                if target.startswith(("http://", "https://", "mailto:")):
                    continue
                resolved = (md_path.parent / target).resolve()
                self.assertTrue(
                    resolved.exists(),
                    f"Broken link {target!r} in {md_path.name} (resolved to {resolved})",
                )

    def test_readme_and_getting_started_link_to_tutorials(self) -> None:
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        getting_started = (REPO_ROOT / "docs" / "GETTING_STARTED.md").read_text(encoding="utf-8")
        self.assertIn("docs/tutorials/README.md", readme)
        self.assertIn("tutorials/README.md", getting_started)


class TutorialExecutionTests(unittest.TestCase):
    def test_every_runnable_block_executes_cleanly(self) -> None:
        """Sweep all tutorials and execute every python/gams block with zero optional deps."""
        tutorial_files = sorted(p for p in TUTORIALS_DIR.glob("*.md") if p.name != "README.md")
        total_blocks = 0
        for md_path in tutorial_files:
            blocks = extract_code_blocks(md_path)
            self.assertGreater(len(blocks), 0, f"{md_path.name} has no runnable code blocks")
            for block in blocks:
                total_blocks += 1
                with self.subTest(file=md_path.name, block=block.index, lang=block.lang):
                    with tempfile.TemporaryDirectory() as tmp:
                        tmp_path = Path(tmp)
                        if block.lang == "python":
                            _, stdout = run_python_block(block.code, tmp_path)
                            self.assertTrue(stdout.strip(), f"{md_path.name} block {block.index} produced no output")
                        else:
                            ctx = run_gams(
                                block.code,
                                base_dir=str(tmp_path),
                                allow_exec=block.allow_exec,
                            )
                            self.assertGreater(len(ctx.solves), 0, f"{md_path.name} block {block.index} had no solves")
                            for solve in ctx.solves:
                                self.assertEqual(
                                    solve.result.solve_status,
                                    SolveStatus.NORMAL_COMPLETION,
                                    f"{md_path.name} block {block.index}: {solve.result.message}",
                                )
        self.assertGreaterEqual(total_blocks, 12)

    def test_tutorial_01_gms_scenarios_numeric_results(self) -> None:
        blocks = extract_code_blocks(TUTORIALS_DIR / "01_gms_scenarios.md")
        self.assertEqual([b.lang for b in blocks], ["gams", "python", "gams", "gams"])

        # Block 1: Multi-period scenario LP + File/Put CSV
        with tempfile.TemporaryDirectory() as tmp:
            ctx = run_gams(blocks[0].code, base_dir=tmp)
            self.assertEqual(len(ctx.solves), 4)
            statuses = [s.result.model_status for s in ctx.solves]
            self.assertEqual(
                statuses,
                [
                    ModelStatus.OPTIMAL,
                    ModelStatus.OPTIMAL,
                    ModelStatus.OPTIMAL,
                    ModelStatus.INFEASIBLE,
                ],
            )
            rep = ctx.params["rep"]
            base_cost = rep.get(("base", "cost"))
            shock_cost = rep.get(("fuel_shock", "cost"))
            high_cost = rep.get(("high_demand", "cost"))
            self.assertGreater(base_cost, 0.0)
            self.assertGreater(shock_cost, base_cost)
            self.assertGreater(high_cost, base_cost)

            csv_path = Path(tmp) / "scenario_summary.csv"
            self.assertTrue(csv_path.is_file())
            with csv_path.open(encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual(len(rows), 4)
            self.assertEqual(rows[-1]["scenario"].strip(), "corridor_cut")
            self.assertEqual(rows[-1]["modelstat"].strip(), "4")

        # Block 2: Python --param & --gams-arg overrides + .lst inspection
        with tempfile.TemporaryDirectory() as tmp:
            ns, stdout = run_python_block(blocks[1].code, Path(tmp))
            self.assertIn("Compile-time f=100 base cost:", stdout)
            self.assertAlmostEqual(ns["base_120"], 1.2 * ns["base_100"], places=6)

        # Block 3: MIP hub opening + RMIP integrality gap
        with tempfile.TemporaryDirectory() as tmp:
            ctx = run_gams(blocks[2].code, base_dir=tmp)
            self.assertEqual(len(ctx.solves), 2)
            self.assertEqual(ctx.solves[0].result.model_status, ModelStatus.OPTIMAL)
            self.assertEqual(ctx.solves[1].result.model_status, ModelStatus.OPTIMAL)
            rmip_cost = ctx.params["rmip_cost"].get(())
            mip_cost = ctx.params["mip_cost"].get(())
            self.assertGreater(mip_cost, rmip_cost)
            self.assertAlmostEqual(mip_cost, 1445.0, places=5)

        # Block 4: NLP convex congestion dispatch
        with tempfile.TemporaryDirectory() as tmp:
            ctx = run_gams(blocks[3].code, base_dir=tmp)
            self.assertEqual(len(ctx.solves), 1)
            self.assertIn(
                ctx.solves[0].result.model_status,
                (ModelStatus.OPTIMAL, ModelStatus.LOCALLY_OPTIMAL),
            )
            nlp_cost = ctx.params["nlp_cost"].get(())
            total_shipped = ctx.params["total_shipped"].get(())
            self.assertGreater(nlp_cost, 153.675)
            self.assertAlmostEqual(total_shipped, 900.0, places=3)

    def test_tutorial_02_opengamspy_numeric_results(self) -> None:
        blocks = extract_code_blocks(TUTORIALS_DIR / "02_opengamspy.md")
        self.assertEqual([b.lang for b in blocks], ["python", "python", "python", "python"])

        with tempfile.TemporaryDirectory() as tmp:
            ns1, out1 = run_python_block(blocks[0].code, Path(tmp))
            self.assertAlmostEqual(ns1["res"].objective_value, 8995.0, places=6)
            self.assertIn("Status: OPTIMAL", out1)

            ns2, out2 = run_python_block(blocks[1].code, Path(tmp))
            self.assertEqual(ns2["res_mip"].model_status, ModelStatus.OPTIMAL)
            self.assertAlmostEqual(ns2["res_nlp"].objective_value, ns2["expected_u"], places=4)
            self.assertIn("NLP Cobb-Douglas utility:", out2)

            ns3, _ = run_python_block(blocks[2].code, Path(tmp))
            sweep = ns3["sweep"]
            self.assertEqual(len(sweep), 5)
            self.assertAlmostEqual(sweep[0]["emissions"], 114.0, places=5)
            self.assertAlmostEqual(sweep[-1]["emissions"], 59.0, places=5)

            ns4, out4 = run_python_block(blocks[3].code, Path(tmp))
            self.assertAlmostEqual(ns4["res"].objective_value, 41.0, places=5)
            self.assertIn("Exported & verified .gms / .lp / .mps", out4)

    def test_tutorial_03_gdx_ogdx_connect_numeric_results(self) -> None:
        blocks = extract_code_blocks(TUTORIALS_DIR / "03_gdx_ogdx_connect.md")
        self.assertEqual([b.lang for b in blocks], ["python", "gams", "python", "python", "python"])

        # Block 1: Direct binary GDX v7 round-trip
        with tempfile.TemporaryDirectory() as tmp:
            _, out1 = run_python_block(blocks[0].code, Path(tmp))
            self.assertIn("Binary GDX v7 round-trip OK", out1)

        # Block 2: GAMS execute_unload + execute_load with projection & field extraction
        with tempfile.TemporaryDirectory() as tmp:
            ctx = run_gams(blocks[1].code, base_dir=tmp)
            self.assertTrue(is_gdx(Path(tmp) / "trn_solution.gdx"))
            self.assertAlmostEqual(ctx.params["z_saved"].get(()), 153.675, places=6)
            self.assertLess(ctx.params["check_diff"].get(()), 1e-9)
            self.assertEqual(set(ctx.sets["active_plants"].elements), {("seattle",), ("san-diego",)})
            self.assertEqual(
                set(ctx.sets["active_markets"].elements),
                {("new-york",), ("chicago",), ("topeka",)},
            )

        # Block 3: Two-stage $gdxin / $load handoff
        with tempfile.TemporaryDirectory() as tmp:
            _, out3 = run_python_block(blocks[2].code, Path(tmp))
            self.assertIn("153.675", out3)

        # Block 4: OGDX JSON & CSV round-trip
        with tempfile.TemporaryDirectory() as tmp:
            _, out4 = run_python_block(blocks[3].code, Path(tmp))
            self.assertIn("OGDX JSON & CSV round-trip OK", out4)

        # Block 5: In-process GAMS Connect ETL pipeline
        with tempfile.TemporaryDirectory() as tmp:
            _, out5 = run_python_block(blocks[4].code, Path(tmp))
            self.assertIn("Connect ETL round-trip OK", out5)

    def test_tutorial_04_mcp_equilibrium_numeric_results(self) -> None:
        blocks = extract_code_blocks(TUTORIALS_DIR / "04_mcp_equilibrium.md")
        self.assertEqual([b.lang for b in blocks], ["gams", "gams", "python"])

        # Block 1: Tax-distorted spatial price equilibrium with binding export quota
        with tempfile.TemporaryDirectory() as tmp:
            ctx = run_gams(blocks[0].code, base_dir=tmp)
            self.assertEqual(ctx.solves[-1].result.model_status, ModelStatus.OPTIMAL)
            self.assertEqual(ctx.params["nredef"].get(()), 0.0)
            self.assertAlmostEqual(ctx.vars["x"].level[("north", "west")], 15.0, places=5)
            self.assertGreater(ctx.params["quota_rent"].get(()), 0.0)
            self.assertGreater(ctx.params["tariff_rev"].get(()), 0.0)
            self.assertLess(ctx.params["trade_bal"].get(()), 1e-6)

        # Block 2: Tax-distorted general equilibrium with Walras' law check
        with tempfile.TemporaryDirectory() as tmp:
            ctx = run_gams(blocks[1].code, base_dir=tmp)
            self.assertEqual(ctx.solves[-1].result.model_status, ModelStatus.OPTIMAL)
            self.assertLess(ctx.params["walras_residual"].get(()), 1e-5)
            self.assertLess(ctx.params["gdp_gap"].get(()), 1e-5)
            self.assertAlmostEqual(ctx.vars["y_leg"].level[()], 0.0, places=6)
            self.assertGreater(ctx.params["leg_loss"].get(()), 0.0)

        # Block 3: OpenGAMSPy MCP + interval complementarity_failures + validator diagnostics
        with tempfile.TemporaryDirectory() as tmp:
            ns, out = run_python_block(blocks[2].code, Path(tmp))
            self.assertEqual(ns["failures"], [])
            self.assertGreater(len(ns["bad"]), 0)
            self.assertIn("Caught expected sense/bound mismatch:", out)
            self.assertIn("Caught expected non-square MCP error:", out)

    def test_tutorial_05_small_cge_numeric_results(self) -> None:
        blocks = extract_code_blocks(TUTORIALS_DIR / "05_small_cge.md")
        self.assertEqual([b.lang for b in blocks], ["gams"])

        with tempfile.TemporaryDirectory() as tmp:
            ctx = run_gams(blocks[0].code, base_dir=tmp)
            self.assertEqual(len(ctx.solves), 4)
            for solve in ctx.solves:
                self.assertEqual(solve.result.model_status, ModelStatus.SOLVED)

            self.assertLess(ctx.params["base_err"].get(()), 1e-7)
            self.assertLess(ctx.params["walras_base"].get(()), 1e-7)
            self.assertLess(ctx.params["hom_price_err"].get(()), 1e-6)
            self.assertLess(ctx.params["hom_qty_err"].get(()), 1e-6)

            macro = ctx.params["macro_res"]
            self.assertAlmostEqual(macro.get(("real_gdp", "tar_tax")), 0.460865, places=5)
            self.assertAlmostEqual(macro.get(("real_gdp", "tar_sav")), 0.362431, places=5)
            self.assertAlmostEqual(macro.get(("welfare_ev", "tar_tax")), -0.393426, places=5)
            self.assertAlmostEqual(macro.get(("welfare_ev", "tar_sav")), 4.924468, places=5)
            self.assertAlmostEqual(macro.get(("gov_rev", "tar_sav")), -21.345508, places=5)

            sec = ctx.params["sec_res"]
            self.assertAlmostEqual(sec.get(("agr", "output", "tar_tax")), 5.741774, places=5)
            self.assertAlmostEqual(sec.get(("mfg", "imports", "tar_tax")), 20.493431, places=5)
            self.assertAlmostEqual(sec.get(("srv", "exports", "tar_sav")), 8.148716, places=5)

            fac = ctx.params["fac_res"]
            self.assertAlmostEqual(fac.get(("lab", "tar_tax")), 5.478580, places=5)
            self.assertAlmostEqual(fac.get(("cap", "tar_tax")), 4.087167, places=5)

            pq = ctx.params["pq_res"]
            self.assertAlmostEqual(pq.get(("mfg", "tar_tax")), 0.966815, places=5)
            self.assertAlmostEqual(pq.get(("mfg", "tar_sav")), 0.965696, places=5)
            self.assertAlmostEqual(pq.get(("srv", "tar_tax")), 1.035484, places=5)

            fiscal = ctx.params["fiscal"]
            self.assertAlmostEqual(fiscal.get(("tar_tax", "gov_sav")), 20.0, places=5)
            self.assertAlmostEqual(fiscal.get(("tar_tax", "ty_pct")), 19.313793, places=5)
            self.assertAlmostEqual(fiscal.get(("tar_sav", "gov_sav")), -11.695759, places=5)

            csv_path = Path(tmp) / "cge_results.csv"
            self.assertTrue(csv_path.is_file())
            with csv_path.open(encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual(len(rows), 19)
            by_key = {(r["group"].strip(), r["name"].strip(), r["indicator"].strip()): r for r in rows}
            self.assertAlmostEqual(float(by_key[("macro", "", "real_gdp")]["tar_tax"]), 0.460865, places=5)
            self.assertAlmostEqual(float(by_key[("macro", "", "welfare_ev")]["tar_sav"]), 4.924468, places=5)
            self.assertAlmostEqual(float(by_key[("sector", "mfg", "imports")]["tar_tax"]), 20.493431, places=5)
            self.assertAlmostEqual(float(by_key[("price_level", "mfg", "pq")]["tar_tax"]), 0.966815, places=5)

    def test_tutorial_05_small_cge_zero_sam_cells(self) -> None:
        """Tutorial 5 handles zero imports, zero exports, single-factor sectors, and zero final demand."""
        blocks = extract_code_blocks(TUTORIALS_DIR / "05_small_cge.md")
        zero_sam = """Table SAM(ac,acp) 'Social Accounting Matrix (row receives, column pays)'
          agr   mfg   srv   lab   cap    tm    ty    hh   gov   inv   row
   agr     10    30    10                            30                40
   mfg     20    60   140                                  20   100    80
   srv     10    30    50                           314    60    20
   lab     80    70   150
   cap          110    90
   tm            20     4
   ty                                                76
   hh                       300   200
   gov                                   24    76
   inv                                               80    20          20
   row          100    40 ;"""
        modified = re.sub(r"Table SAM\(ac,acp\).*?;", zero_sam, blocks[0].code, count=1, flags=re.DOTALL)
        self.assertNotEqual(modified, blocks[0].code)

        with tempfile.TemporaryDirectory() as tmp:
            ctx = run_gams(modified, base_dir=tmp)
            self.assertEqual(len(ctx.solves), 4)
            for solve in ctx.solves:
                self.assertEqual(solve.result.model_status, ModelStatus.SOLVED)

            self.assertLess(ctx.params["base_err"].get(()), 1e-7)
            self.assertLess(ctx.params["walras_base"].get(()), 1e-7)
            self.assertLess(ctx.params["hom_price_err"].get(()), 1e-6)
            self.assertLess(ctx.params["hom_qty_err"].get(()), 1e-6)
            for scen in ("tar_tax", "tar_sav"):
                self.assertLess(ctx.params["walras_chk"].get((scen,)), 1e-7)

            sec = ctx.params["sec_res"]
            self.assertNotIn(("agr", "imports", "tar_tax"), sec.values)
            self.assertNotIn(("srv", "exports", "tar_tax"), sec.values)
            self.assertGreater(sec.get(("mfg", "imports", "tar_tax")), 0.0)
            self.assertAlmostEqual(ctx.params["macro_res"].get(("real_gdp", "tar_tax")), 0.371403, places=5)

    def test_tutorial_05_skipped_excerpts_match_full_program(self) -> None:
        """Every non-empty line in skipped GAMS excerpts of tutorial 05 appears in the full program."""
        text = (TUTORIALS_DIR / "05_small_cge.md").read_text(encoding="utf-8")
        skipped: list[str] = []
        runnable: list[str] = []
        for match in _FENCE_RE.finditer(text):
            if match.group("lang").lower() not in ("gams", "gms"):
                continue
            meta = (match.group("meta") or "").lower()
            if "skip" in meta:
                skipped.append(match.group("body"))
            else:
                runnable.append(match.group("body"))

        self.assertEqual(len(runnable), 1)
        self.assertGreaterEqual(len(skipped), 10)
        full_lines = {"".join(line.split()) for line in runnable[0].splitlines() if line.strip()}
        for idx, snippet in enumerate(skipped, start=1):
            for line in snippet.splitlines():
                norm = "".join(line.split())
                if norm:
                    self.assertIn(
                        norm,
                        full_lines,
                        f"Skipped excerpt {idx} line not in full program: {line!r}",
                    )


if __name__ == "__main__":
    unittest.main()
