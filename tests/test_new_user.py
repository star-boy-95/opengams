"""Data loss and tracebacks that a new user of the CLI ran into."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import socket
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from opengams.cli import main
from opengams.errors import OpenGAMSError
from opengams.gdx.binary import is_gdx
from opengams.manage import setup as setup_mod
from opengams.models import get_library_model_source


def run_cli(*argv: str) -> tuple[int, str]:
    err = io.StringIO()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
        code = main(list(argv))
    return code, err.getvalue()


class TempDirTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)


class OutputTests(TempDirTest):
    def setUp(self) -> None:
        super().setUp()
        self.model = self.root / "trnsport.gms"
        self.model.write_text(get_library_model_source("trnsport"), encoding="utf-8")

    def test_gdx_extension_writes_binary_gdx(self) -> None:
        out = self.root / "out.gdx"
        self.assertEqual(run_cli("run", str(self.model), "-q", "--ogdx", str(out))[0], 0)
        self.assertTrue(is_gdx(out))
        code, err = run_cli("export", str(self.model), "--format", "json", "-o", str(self.root / "e.gdx"))
        self.assertEqual(code, 2)
        self.assertIn("run --ogdx", err)

    def test_output_over_the_model_is_refused(self) -> None:
        source = self.model.read_bytes()
        for argv in (["run", "-q", "--lst"], ["run", "-q", "--ogdx"], ["export", "-o"]):
            code, err = run_cli(argv[0], str(self.model), *argv[1:], str(self.model))
            self.assertEqual((code, self.model.read_bytes()), (2, source), argv)
            self.assertIn("Refusing to overwrite", err)

    def test_run_on_a_directory_is_one_line(self) -> None:
        code, err = run_cli("run", str(self.root))
        self.assertEqual((code, len(err.strip().splitlines())), (2, 1), err)

    def test_busy_port_is_one_line(self) -> None:
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            port = str(taken.getsockname()[1])
            for argv in (["studio"], ["manage", "ui", str(self.root)]):
                code, err = run_cli(*argv, "--port", port, "--no-open")
                self.assertEqual(code, 2)
                self.assertIn(f"Port {port} is already in use", err)


class OverwriteTests(TempDirTest):
    @unittest.skipUnless(importlib.util.find_spec("openpyxl"), "needs openpyxl")
    def test_sam_template_keeps_an_existing_workbook(self) -> None:
        book = self.root / "sam.xlsx"
        book.write_bytes(b"my edits")
        code, err = run_cli("manage", "sam-template", str(book))
        self.assertEqual((code, book.read_bytes()), (2, b"my edits"))
        self.assertIn("--force", err)
        self.assertEqual(run_cli("manage", "sam-template", str(book), "--force")[0], 0)
        self.assertNotEqual(book.read_bytes(), b"my edits")

    def test_setup_keeps_edited_model_files(self) -> None:
        source = self.root / "source"
        source.mkdir()
        (source / "run.gms").write_text("Scalar a / 1 /;\n", encoding="utf-8")
        project = self.root / "project"
        argv = ["manage", "setup", str(project), "--source-dir", str(source), "--skip-preflight"]
        self.assertEqual(run_cli(*argv)[0], 0)
        self.assertEqual(run_cli(*argv)[0], 0)  # an untouched model is refreshed as before
        edited = project / "model" / "run.gms"
        edited.write_text("Scalar a / 2 /;\n", encoding="utf-8")
        code, err = run_cli(*argv)
        self.assertEqual((code, edited.read_text(encoding="utf-8")), (2, "Scalar a / 2 /;\n"))
        self.assertIn("--force", err)
        self.assertEqual(run_cli(*argv, "--force")[0], 0)
        self.assertEqual(edited.read_text(encoding="utf-8"), "Scalar a / 1 /;\n")


class DownloadTests(TempDirTest):
    def download(self, header: tuple[str, str], body: bytes) -> tuple[int, str]:
        """Fetch from a local server that hangs up early; returns the number of requests and the error."""
        requests = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                requests.append(self.path)
                self.send_response(200)
                self.send_header(*header)
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        real = urllib.request.urlopen
        local = f"http://127.0.0.1:{server.server_address[1]}/a.tar.gz"
        try:
            with mock.patch("urllib.request.urlopen", lambda req, timeout: real(local, timeout=timeout)):
                with self.assertRaises(OpenGAMSError) as caught:
                    setup_mod._download_archive("https://example.invalid/a.tar.gz", self.root / "a.tar.gz")
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
        return len(requests), str(caught.exception)

    def test_broken_downloads_are_retried_then_reported(self) -> None:
        for header, body in ((("Transfer-Encoding", "chunked"), b"100\r\nshort"), (("Content-Length", "1000"), b"short")):
            count, message = self.download(header, body)
            self.assertEqual(count, setup_mod.DOWNLOAD_ATTEMPTS)
            self.assertIn("IncompleteRead", message)
            self.assertIn("--archive", message)
            self.assertNotIn("\n", message)


if __name__ == "__main__":
    unittest.main()
