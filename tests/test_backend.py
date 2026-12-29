import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from opengams import __version__, _backend
from opengams.doctor import _collect_platform_info


class BackendTests(unittest.TestCase):
    def test_version(self):
        manifest = (Path(__file__).resolve().parents[1] / "Cargo.toml").read_text()
        self.assertIn(f'version = "{__version__}"', manifest.splitlines())
        if _backend.native is not None:
            self.assertEqual(__version__, _backend.native.__version__)

    def test_unavailable(self):
        for module in (None, object()):
            with patch.dict(sys.modules, opengams_fast=module):
                self.assertIsNone(_backend._select("auto"))
                with self.assertRaisesRegex(ImportError, "requires opengams-fast"):
                    _backend._select("rust")
        with self.assertRaisesRegex(ValueError, "OPENGAMS_BACKEND"):
            _backend._select("other")

    def test_python_never_imports_extension(self):
        subprocess.run(
            [sys.executable, "-c", "import opengams, sys; assert 'opengams_fast' not in sys.modules"],
            env=dict(os.environ, OPENGAMS_BACKEND="python"), check=True,
        )

    def test_doctor(self):
        backend = _collect_platform_info()["backend"]
        self.assertEqual(backend, "python" if _backend.native is None else "rust")
        if os.getenv("OPENGAMS_BACKEND") in ("python", "rust"):
            self.assertEqual(backend, os.environ["OPENGAMS_BACKEND"])
