"""The listing comparison includes the complete text, even on failure."""

import unittest
from copy import deepcopy

from equivalence import classify
from listings import cases
from reference import observe


class ListingTests(unittest.TestCase):
    def test_source_and_layout_cases_are_distinct(self):
        jobs = [job for _, job, _ in cases()]
        self.assertEqual(len({job["source"] for job in jobs}), 256)
        self.assertTrue(all(job["options"]["listing"] for job in jobs))
        self.assertTrue(all(not job["options"]["allow_file_io"] for job in jobs))

    def test_text_must_be_present_and_unchanged(self):
        ref, _ = observe(
            {"source": "scalar a /3/;display a;", "options": {"listing": True}}
        )
        self.assertIn("3.000", ref["listing"])
        obs = deepcopy(ref)
        obs["listing"] += " "
        self.assertEqual(classify(ref, obs, None, None)[0], "different")
        obs.pop("listing")
        self.assertEqual(classify(ref, obs, None, None)[0], "different")

    def test_error_listing_keeps_filename_and_line(self):
        result, _ = observe(
            {
                "source": "scalar a;\na=1/0;",
                "options": {"listing": True, "filename": "x.gms"},
            }
        )
        self.assertEqual(
            result["listing"],
            "**** EvaluationError (x.gms, line 2): Division by zero\n",
        )
