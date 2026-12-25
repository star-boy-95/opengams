"""MANAGE-WB's data step gtapSamV6.gms for Ghana, from start to finish without GAMS.

Needs a patched MANAGE-WB checkout, which is never part of this repository: set
OPENGAMS_MANAGE_WB_DIR to it. The test works on a copy. It is skipped without IPOPT or openpyxl.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from opengams.ir import ModelStatus, row_violations
from opengams.lang.runtime import GAMSRuntime
from opengams.solvers.ipopt import IPOPTSolver

SOURCE = os.environ.get("OPENGAMS_MANAGE_WB_DIR", "")
MISSING = [
    *(["ipopt"] if not IPOPTSolver().is_available() else []),
    *(["openpyxl"] if importlib.util.find_spec("openpyxl") is None else []),
]


@unittest.skipUnless(SOURCE, "OPENGAMS_MANAGE_WB_DIR is not set")
@unittest.skipIf(MISSING, f"not installed: {', '.join(MISSING)}")
class GhanaDataStepTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name) / "manage"
        shutil.copytree(SOURCE, cls.root, ignore=shutil.ignore_patterns(".git", "GHA"))
        subprocess.run(
            [sys.executable, "mac/settings.py", "Prepare GTAP SAM", "Version=gtapData9", "regName=GHA", "QCPSolver=IPOPT"],
            cwd=cls.root, check=True)
        runtime = GAMSRuntime(base_dir=str(cls.root), filename="gtapSamV6.gms", allow_exec=True)
        cls.ctx = runtime.run_source((cls.root / "gtapSamV6.gms").read_text(encoding="utf-8", errors="replace"))

    def test_balancing_problem(self):
        self.assertEqual(len(self.ctx.solves), 1)
        problem, result = self.ctx.solves[0].problem, self.ctx.solves[0].result
        self.assertEqual((problem.num_eqs, problem.num_vars), (922, 2512))  # as GAMS generates it
        self.assertEqual(result.model_status, ModelStatus.LOCALLY_OPTIMAL)
        self.assertLess(abs(result.objective_value / 0.0033987966 - 1.0), 1e-5)
        self.assertEqual(row_violations(problem, result.primal), [])
        self.assertEqual(self.ctx.models["hpd"].results["numinfes"], 0)

    def test_workbooks(self):
        import openpyxl

        def cells(name, sheet):
            book = openpyxl.load_workbook(self.root / "reg" / "GHA" / name, data_only=True)
            found = next(ws for ws in book if ws.title.lower() == sheet.lower())
            return list(found.iter_rows(values_only=True))

        rows = cells("SAM_GHA_GTAP.xlsx", "Proto-SAM")
        table = {
            (str(row[0]).lower(), str(head).lower()): value
            for row in rows[1:] for head, value in zip(rows[0][1:], row[1:]) if isinstance(value, (int, float)) and value
        }
        expected = self.ctx.params["p_protosam"].values
        self.assertEqual(set(table), set(expected))
        for key, value in expected.items():
            self.assertAlmostEqual(table[key], value, delta=1e-9 * max(1.0, abs(value)))
        for account in {name for key in table for name in key}:
            paid = sum(value for (row, _), value in table.items() if row == account)
            received = sum(value for (_, col), value in table.items() if col == account)
            self.assertAlmostEqual(paid, received, delta=1e-6, msg=account)
        for sheet, least in (("SAM", 2000), ("Energy", 5000), ("GDPComposition", 300), ("nutrients", 50)):
            count = sum(isinstance(v, (int, float)) for row in cells("BaseBridge_GHA_GTAP_9.xlsx", sheet) for v in row)
            self.assertGreater(count, least, sheet)


if __name__ == "__main__":
    unittest.main()
