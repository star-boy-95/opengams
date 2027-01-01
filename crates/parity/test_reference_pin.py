import contextlib
import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from reference import REFERENCE, ROOT, observe, opengams
from reference_pin import LEGACY, PINS, Reference, identify, selected
from run import cases, corpus, reference_worker


class ReferenceTests(unittest.TestCase):
    def test_default_and_explicit_pin(self):
        with patch.dict(os.environ, {}, clear=True):
            # The package of this repository is newer than every pin.
            with self.assertRaisesRegex(ValueError, LEGACY):
                selected()
            os.environ["OPENGAMS_REFERENCE_ROOT"] = str(REFERENCE.root)
            self.assertEqual(selected(), REFERENCE)
            os.environ["OPENGAMS_REFERENCE_COMMIT"] = REFERENCE.commit
            self.assertEqual(selected(), REFERENCE)
            os.environ["OPENGAMS_REFERENCE_COMMIT"] = "0" * 40
            with self.assertRaisesRegex(ValueError, "clean git archive"):
                selected()

    def test_different_revision_rejected_before_import(self):
        other = next(pin for pin in PINS if pin != REFERENCE.commit)
        with self.assertRaisesRegex(ValueError, other):
            identify(REFERENCE.root, other)
        with (
            TemporaryDirectory() as tmp,
            self.assertRaisesRegex(ValueError, "Cannot read reference"),
        ):
            identify(Path(tmp))

    def test_reference_and_fixtures_share_the_selected_archive(self):
        self.assertEqual(Path(opengams.__file__).resolve().parents[1], REFERENCE.root)
        self.assertEqual(opengams.__version__, REFERENCE.version)
        self.assertEqual(corpus.ROOT, REFERENCE.root)
        self.assertEqual(len(list(cases("library", None))), 7)
        with patch.object(sys, "path", sys.path.copy()):
            self.assertEqual(len(list(cases("tutorials", None))), 7)
            self.assertEqual(sys.modules["test_tutorials"].REPO_ROOT, REFERENCE.root)

    def test_worker_uses_the_same_pin_after_chdir(self):
        # A macro-expanded comment was a syntax error on 0.6.3.
        job = {"source": "$setglobal off '*'\n%off%$include missing.gms\nscalar a /1/;"}
        expected, _ = observe(job)
        self.assertEqual("error" in expected, REFERENCE.commit == LEGACY)
        with (
            TemporaryDirectory() as tmp,
            contextlib.chdir(tmp),
            patch.dict(os.environ, OPENGAMS_REFERENCE_ROOT="."),
        ):
            actual, _ = reference_worker(job, 10)
        self.assertEqual(json.loads(json.dumps(expected)), actual)


class CacheTests(unittest.TestCase):
    old, *_, new = (
        Reference(ROOT, pin, version) for pin, (version, _) in PINS.items()
    )

    def test_pin_survives_reopen_and_mismatch(self):
        for first, other in [(self.old, self.new), (self.new, self.old)]:
            with TemporaryDirectory() as tmp:
                work = Path(tmp)
                first.check_cache(work)
                with self.assertRaisesRegex(ValueError, "Different reference pin"):
                    other.check_cache(work)
                first.check_cache(work)
                marker = json.loads((work / "oracle/reference.json").read_text())
                self.assertEqual(
                    marker, {"commit": first.commit, "version": first.version}
                )

    def test_manage_recordings_are_bound_to_their_own_reference(self):
        with TemporaryDirectory() as work:
            folder = Path(work)
            self.old.check_recording(folder)
            with self.assertRaises(ValueError):
                self.new.check_recording(folder)
            (folder / "reference.json").write_text(
                json.dumps({"commit": self.new.commit, "version": self.new.version})
            )
            self.new.check_recording(folder)
            with self.assertRaises(ValueError):
                self.old.check_recording(folder)

    def test_unmarked_cache_is_legacy_only(self):
        for existing in ("oracle/job.gz", "oracle/job.trusted.gz", "tests.jsonl"):
            with TemporaryDirectory() as tmp:
                work = Path(tmp)
                (work / "oracle").mkdir()
                (work / existing).write_bytes(b"old")
                with self.assertRaisesRegex(ValueError, "Unpinned"):
                    self.new.check_cache(work)
                self.assertFalse((work / "oracle/reference.json").exists())
                self.old.check_cache(work)
                self.assertEqual((work / existing).read_bytes(), b"old")
