import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from steel import compare, note


class PublishedTests(unittest.TestCase):
    def test_last_printed_digit_and_missing_rows(self):
        with TemporaryDirectory() as work:
            paper = Path(work) / "published.csv"
            result = Path(work) / "results.csv"
            paper.write_text(
                "scenario,region_group,technology,metric,published\n"
                "base,all,all,output,11.0\n"
                "base,all,all,leakage,4\n"
                "missing,all,all,output,2\n"
            )
            result.write_text(
                "scenario,region_group,technology,output,leakage\nBASE,all,all,11.1,4.5\n"
            )
            checks = compare(paper, result)
            self.assertEqual(
                checks, {"count": 3, "within": 1, "missing": 1, "worst": "0.5"}
            )
            self.assertIn("0.5 percentage", note([{"published": checks}]))
            self.assertFalse(note([{}]))
