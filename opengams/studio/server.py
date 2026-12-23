"""Zero-dependency HTTP server for OpenGAMS Studio & MIRO Web IDE."""

from __future__ import annotations

import json
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from opengams.errors import OpenGAMSError
from opengams.lang.runtime import GAMSRuntime
from opengams.models import get_library_model_source, list_library_models
from opengams.reporting.listing import context_to_dict
from opengams.solvers.external import export_cplex_lp, export_mps
from opengams.solvers.registry import DEFAULT_REGISTRY


STATIC_DIR = Path(__file__).parent / "static"


def handle_run_request(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Execute a .gms model payload (reusable for HTTP handler and unit tests)."""
    source = str(payload.get("source", ""))
    solver = payload.get("solver")
    if solver in ("", "auto", None):
        solver = None
    param_overrides = payload.get("param_overrides") or {}
    check_only = bool(payload.get("check_only", False))

    if not source.strip():
        return 400, {"ok": False, "error": "Empty GAMS source code"}

    try:
        rt = GAMSRuntime(
            forced_solver=solver,
            param_overrides=param_overrides,
            check_only=check_only,
        )
        ctx = rt.run_source(source)
        data = context_to_dict(ctx)
        data["ok"] = True
        return 200, data
    except OpenGAMSError as exc:
        return 400, {"ok": False, "error": str(exc)}
    except Exception as exc:
        return 500, {"ok": False, "error": f"Internal error: {exc}"}


def handle_export_request(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    source = str(payload.get("source", ""))
    fmt = str(payload.get("format", "lp")).lower()
    param_overrides = payload.get("param_overrides") or {}

    try:
        rt = GAMSRuntime(param_overrides=param_overrides, check_only=True)
        ctx = rt.run_source(source)
        if fmt == "json":
            content = json.dumps(context_to_dict(ctx), indent=2)
            ext = "ogdx.json"
        else:
            if not ctx.solves:
                return 400, {"ok": False, "error": "No Solve statement found in model"}
            prob = ctx.solves[-1].problem
            content = export_cplex_lp(prob) if fmt == "lp" else export_mps(prob)
            ext = fmt
        return 200, {"ok": True, "format": fmt, "extension": ext, "content": content}
    except OpenGAMSError as exc:
        return 400, {"ok": False, "error": str(exc)}


class StudioRequestHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status: int, data: Any) -> None:
        raw = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_bytes(self, status: int, content: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            index_file = STATIC_DIR / "index.html"
            self._send_bytes(200, index_file.read_bytes(), "text/html; charset=utf-8")
            return

        if path == "/api/models":
            self._send_json(200, {"models": list_library_models()})
            return

        if path.startswith("/api/models/"):
            name = path.removeprefix("/api/models/").strip("/")
            try:
                src = get_library_model_source(name)
                self._send_json(200, {"name": name, "source": src})
            except FileNotFoundError as exc:
                self._send_json(404, {"error": str(exc)})
            return

        if path == "/api/solvers":
            self._send_json(200, {"solvers": DEFAULT_REGISTRY.list_solvers()})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {path}"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length > 0 else b"{}"
        try:
            payload = json.loads(body.decode("utf-8"))
        except json.JSONDecodeError:
            self._send_json(400, {"ok": False, "error": "Invalid JSON body"})
            return

        if path == "/api/run":
            status, data = handle_run_request(payload)
            self._send_json(status, data)
            return

        if path == "/api/export":
            status, data = handle_export_request(payload)
            self._send_json(status, data)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {path}"})


def create_studio_server(host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), StudioRequestHandler)


def run_studio_server(host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True) -> None:
    server = create_studio_server(host=host, port=port)
    url = f"http://{host}:{port}"
    print(f"OpenGAMS Studio & MIRO running at {url}  (Press Ctrl+C to stop)")
    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down OpenGAMS Studio.")
    finally:
        server.server_close()
