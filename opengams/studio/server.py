"""Zero-dependency HTTP server for OpenGAMS Studio & MIRO Web IDE."""

from __future__ import annotations

import html
import ipaddress
import json
import math
import secrets
import socket
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import unquote, urlparse

from opengams.errors import OpenGAMSError
from opengams.gdx import ogdx as ogdx_mod
from opengams.lang import ast_nodes as ast
from opengams.lang.parser import parse_gams
from opengams.lang.runtime import ExecutionContext, GAMSRuntime
from opengams.models import get_library_model_source, list_library_models
from opengams.reporting.listing import context_to_dict
from opengams.solvers.external import export_cplex_lp, export_mps
from opengams.solvers.registry import DEFAULT_REGISTRY


STATIC_DIR = Path(__file__).parent / "static"
SESSION_TOKEN_PLACEHOLDER = "__OPENGAMS_SESSION_TOKEN__"
MAX_REQUEST_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _is_loopback_host(host: str) -> bool:
    return host.strip().lower().strip("[]") in LOOPBACK_HOSTS


def _is_ipv6_host(host: str) -> bool:
    norm = host.strip().strip("[]")
    if ":" not in norm:
        return False
    addr_part = norm.split("%", 1)[0]
    try:
        return isinstance(ipaddress.ip_address(addr_part), ipaddress.IPv6Address)
    except ValueError:
        return True


def _normalize_extra_host(raw: str, bound_port: int) -> set[str]:
    cleaned = raw.strip().lower()
    if not cleaned:
        return set()
    if cleaned.startswith("["):
        if "]:" in cleaned:
            return {cleaned}
        if cleaned.endswith("]"):
            return {cleaned, f"{cleaned}:{bound_port}"}
        return {cleaned}
    if cleaned.count(":") > 1:
        bracketed = f"[{cleaned}]"
        return {bracketed, f"{bracketed}:{bound_port}"}
    if ":" in cleaned:
        _, port_part = cleaned.rsplit(":", 1)
        if port_part.isdigit():
            return {cleaned}
    return {cleaned, f"{cleaned}:{bound_port}"}


def _build_allowed_hosts(
    bound_host: str,
    bound_port: int,
    extra_hosts: Optional[Iterable[str]] = None,
) -> set[str]:
    allowed: set[str] = {
        f"127.0.0.1:{bound_port}",
        f"localhost:{bound_port}",
        f"[::1]:{bound_port}",
    }
    if bound_port == 80:
        allowed.update({"127.0.0.1", "localhost", "[::1]"})

    norm = bound_host.strip().lower().strip("[]")
    if norm and norm not in ("0.0.0.0", "::", *LOOPBACK_HOSTS):
        formatted = f"[{norm}]" if ":" in norm else norm
        allowed.add(f"{formatted}:{bound_port}")
        if bound_port == 80:
            allowed.add(formatted)

    if extra_hosts:
        for h in extra_hosts:
            allowed.update(_normalize_extra_host(h, bound_port))
    return allowed


def _program_needs_full_execution(program: ast.Program) -> bool:
    """Return True if LP/MPS export requires full execution (solving intermediate models)."""
    solve_count = 0
    unloaded = False
    needs_full = False

    def _walk(stmts: list[ast.Statement], in_control: bool) -> None:
        nonlocal solve_count, unloaded, needs_full
        for stmt in stmts:
            if needs_full:
                return
            if isinstance(stmt, ast.SolveStmt):
                solve_count += 1
                if solve_count > 1 or in_control:
                    needs_full = True
                    return
            elif isinstance(stmt, (ast.LoopStmt, ast.ForStmt, ast.WhileStmt, ast.RepeatStmt)):
                if solve_count > 0:
                    needs_full = True
                    return
                _walk(stmt.body, True)
            elif isinstance(stmt, ast.IfStmt):
                if solve_count > 0:
                    needs_full = True
                    return
                _walk(stmt.then_body, True)
                elif_branches = getattr(stmt, "elif_branches", None)
                if elif_branches:
                    for branch in elif_branches:
                        if isinstance(branch, tuple) and len(branch) >= 2:
                            _walk(branch[1], True)
                        elif hasattr(branch, "body"):
                            _walk(branch.body, True)
                _walk(stmt.else_body, True)
            elif isinstance(stmt, (ast.ExecuteStmt, ast.EmbeddedCodeStmt)):
                needs_full = True  # a check run skips these, but later statements may use their results
                return
            elif isinstance(stmt, ast.GdxStmt) and unloaded and stmt.action != "unload":
                needs_full = True
                return
            elif isinstance(stmt, (ast.AssignStmt, ast.AbortStmt, ast.GdxStmt, ast.PutStmt)):
                unloaded = unloaded or isinstance(stmt, ast.GdxStmt)
                if solve_count > 0:
                    needs_full = True
                    return

    _walk(program.statements, False)
    return needs_full


def _needs_full_execution_for_export(
    source: str,
    *,
    base_dir: Optional[str] = None,
    allow_file_io: bool = True,
) -> bool:
    """Parse GAMS source and return True if LP/MPS export requires full solve execution."""
    program = parse_gams(source, base_dir=base_dir, allow_file_io=allow_file_io)
    return _program_needs_full_execution(program)


def _clean_ogdx_num(val: float) -> Any:
    if math.isnan(val):
        return None
    if math.isinf(val):
        return "+INF" if val > 0 else "-INF"
    return val


def _context_to_ogdx(ctx: ExecutionContext) -> dict[str, Any]:
    """Serialize ExecutionContext to an OGDX-compatible dict."""
    if hasattr(ogdx_mod, "context_to_ogdx_dict"):
        return ogdx_mod.context_to_ogdx_dict(ctx)

    payload: dict[str, Any] = {
        "format": "ogdx",
        "version": "1.0",
        "title": ctx.title,
        "sets": {},
        "parameters": {},
        "variables": {},
        "equations": {},
    }
    for name, sym in ctx.sets.items():
        payload["sets"][name] = {
            "domain": sym.domain,
            "description": sym.description,
            "elements": [list(e) for e in sym.elements],
        }
    for name, sym in ctx.params.items():
        payload["parameters"][name] = {
            "domain": sym.domain,
            "description": sym.description,
            "is_scalar": sym.is_scalar,
            "values": [
                {"key": list(k), "value": _clean_ogdx_num(v)}
                for k, v in sym.values.items()
            ],
        }
    for name, sym in ctx.vars.items():
        keys = sorted(set(sym.level.keys()) | set(sym.marginal.keys()))
        payload["variables"][name] = {
            "domain": sym.domain,
            "type": sym.var_type.value,
            "description": sym.description,
            "records": [
                {
                    "key": list(k),
                    "level": _clean_ogdx_num(sym.level.get(k, 0.0)),
                    "marginal": _clean_ogdx_num(sym.marginal.get(k, 0.0)),
                    "lower": _clean_ogdx_num(sym.effective_bounds(k)[0]),
                    "upper": _clean_ogdx_num(sym.effective_bounds(k)[1]),
                }
                for k in keys
            ],
        }
    for name, sym in ctx.eqs.items():
        keys = sorted(set(sym.level.keys()) | set(sym.marginal.keys()))
        payload["equations"][name] = {
            "domain": sym.domain,
            "description": sym.description,
            "records": [
                {
                    "key": list(k),
                    "level": _clean_ogdx_num(sym.level.get(k, 0.0)),
                    "marginal": _clean_ogdx_num(sym.marginal.get(k, 0.0)),
                }
                for k in keys
            ],
        }
    return payload


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def _validate_param_overrides(raw: Any) -> tuple[Optional[str], dict[str, Any]]:
    if raw is None:
        return None, {}
    if not isinstance(raw, dict):
        return "'param_overrides' must be a JSON object", {}
    cleaned: dict[str, Any] = {}
    for pname, pval in raw.items():
        if not isinstance(pname, str) or not pname.strip():
            return "Parameter override names must be non-empty strings", {}
        if _is_finite_number(pval):
            cleaned[pname] = float(pval)
        elif isinstance(pval, dict):
            sub: dict[str, float] = {}
            for k, v in pval.items():
                if not isinstance(k, str):
                    return f"Parameter override index for {pname!r} must be a string", {}
                if not _is_finite_number(v):
                    return f"Parameter override value for {pname!r}[{k!r}] must be a finite number", {}
                sub[k] = float(v)
            cleaned[pname] = sub
        else:
            return f"Parameter override value for {pname!r} must be a finite number or object", {}
    return None, cleaned


def _validate_common_payload(
    payload: Any,
) -> tuple[Optional[tuple[int, dict[str, Any]]], str, Optional[str], dict[str, Any]]:
    if not isinstance(payload, dict):
        return (400, {"ok": False, "error": "Request body must be a JSON object"}), "", None, {}

    raw_source = payload.get("source", "")
    if not isinstance(raw_source, str):
        return (400, {"ok": False, "error": "'source' must be a string"}), "", None, {}
    if not raw_source.strip():
        return (400, {"ok": False, "error": "Empty GAMS source code"}), "", None, {}

    solver = payload.get("solver")
    if solver in ("", "auto", None):
        solver = None
    elif not isinstance(solver, str):
        return (400, {"ok": False, "error": "'solver' must be a string"}), "", None, {}

    err, param_overrides = _validate_param_overrides(payload.get("param_overrides"))
    if err is not None:
        return (400, {"ok": False, "error": err}), "", None, {}

    return None, raw_source, solver, param_overrides


def handle_run_request(payload: Any) -> tuple[int, dict[str, Any]]:
    """Execute a .gms model payload (reusable for HTTP handler and unit tests)."""
    err_resp, source, solver, param_overrides = _validate_common_payload(payload)
    if err_resp is not None:
        return err_resp

    check_only = bool(payload.get("check_only", False))

    try:
        rt = GAMSRuntime(
            forced_solver=solver,
            param_overrides=param_overrides,
            check_only=check_only,
            allow_file_io=False,
            allow_exec=False,
        )
        ctx = rt.run_source(source)
        data = context_to_dict(ctx)
        data["ok"] = True
        return 200, data
    except OpenGAMSError as exc:
        return 400, {"ok": False, "error": str(exc)}
    except RecursionError:
        return 400, {"ok": False, "error": "Input is too deeply nested"}
    except Exception as exc:
        return 500, {"ok": False, "error": f"Internal error: {exc}"}


def handle_export_request(payload: Any) -> tuple[int, dict[str, Any]]:
    err_resp, source, solver, param_overrides = _validate_common_payload(payload)
    if err_resp is not None:
        return err_resp

    raw_fmt = payload.get("format", "lp")
    if not isinstance(raw_fmt, str):
        return 400, {"ok": False, "error": "'format' must be a string"}
    fmt = raw_fmt.strip().lower()
    if fmt not in ("lp", "mps", "json"):
        return 400, {"ok": False, "error": f"Unsupported export format: {fmt!r}"}

    try:
        if fmt == "json":
            rt = GAMSRuntime(
                forced_solver=solver,
                param_overrides=param_overrides,
                check_only=False,
                allow_file_io=False,
                allow_exec=False,
            )
            ctx = rt.run_source(source)
            content = json.dumps(_context_to_ogdx(ctx), indent=2)
            ext = "ogdx.json"
        else:
            check_only = not _needs_full_execution_for_export(
                source, allow_file_io=False
            )
            rt = GAMSRuntime(
                forced_solver=solver,
                param_overrides=param_overrides,
                check_only=check_only,
                allow_file_io=False,
                allow_exec=False,
            )
            ctx = rt.run_source(source)
            if not ctx.solves:
                return 400, {"ok": False, "error": "No Solve statement found in model"}
            prob = ctx.solves[-1].problem
            content = export_cplex_lp(prob) if fmt == "lp" else export_mps(prob)
            ext = fmt
        return 200, {"ok": True, "format": fmt, "extension": ext, "content": content}
    except OpenGAMSError as exc:
        return 400, {"ok": False, "error": str(exc)}
    except RecursionError:
        return 400, {"ok": False, "error": "Input is too deeply nested"}
    except Exception as exc:
        return 500, {"ok": False, "error": f"Internal error: {exc}"}


class StudioHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer storing Studio session token and allowed Host set."""

    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        RequestHandlerClass: type[BaseHTTPRequestHandler],
        *,
        session_token: Optional[str] = None,
        allowed_hosts: Optional[Iterable[str]] = None,
    ) -> None:
        host, port = server_address
        bind_host = host.strip()
        if bind_host.startswith("[") and bind_host.endswith("]"):
            bind_host = bind_host[1:-1]
        if _is_ipv6_host(bind_host):
            self.address_family = socket.AF_INET6
        super().__init__((bind_host, port), RequestHandlerClass)
        self.session_token: str = session_token or secrets.token_urlsafe(24)
        bound_host = str(self.server_address[0])
        bound_port = int(self.server_address[1])
        self.allowed_hosts: set[str] = _build_allowed_hosts(
            bound_host, bound_port, extra_hosts=allowed_hosts
        )


class StudioHTTPServerV6(StudioHTTPServer):
    """IPv6 variant of StudioHTTPServer."""

    address_family = socket.AF_INET6


class StudioRequestHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_common_security_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")

    def _send_json(self, status: int, data: Any) -> None:
        raw = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self._send_common_security_headers()
        self.end_headers()
        self.wfile.write(raw)

    def _send_bytes(self, status: int, content: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(content)))
        self._send_common_security_headers()
        self.end_headers()
        self.wfile.write(content)

    def _validate_host(self) -> bool:
        host_header = (self.headers.get("Host") or "").strip().lower()
        allowed = getattr(self.server, "allowed_hosts", set())
        if not host_header or host_header not in allowed:
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Forbidden Host header"})
            return False
        return True

    def _validate_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is not None:
            allowed = getattr(self.server, "allowed_hosts", set())
            allowed_origins = {f"http://{h}" for h in allowed}
            if origin.strip().lower() not in allowed_origins:
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Forbidden Origin header"})
                return False
        return True

    def _validate_token(self) -> bool:
        expected = getattr(self.server, "session_token", "")
        provided = self.headers.get("X-OpenGAMS-Token", "")
        if not expected or not provided:
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": "Missing or invalid X-OpenGAMS-Token"},
            )
            return False
        try:
            valid = secrets.compare_digest(provided, expected)
        except (TypeError, ValueError):
            valid = False
        if not valid:
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": "Missing or invalid X-OpenGAMS-Token"},
            )
            return False
        return True

    def _validate_json_content_type(self) -> bool:
        raw_ct = (self.headers.get("Content-Type") or "").strip().lower()
        media_type = raw_ct.split(";", 1)[0].strip()
        if media_type != "application/json":
            self._send_json(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                {"ok": False, "error": "Content-Type must be application/json"},
            )
            return False
        return True

    def do_GET(self) -> None:
        if not self._validate_host():
            return

        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            index_file = STATIC_DIR / "index.html"
            token = html.escape(getattr(self.server, "session_token", ""), quote=True)
            rendered = index_file.read_text(encoding="utf-8").replace(
                SESSION_TOKEN_PLACEHOLDER, token
            )
            self._send_bytes(200, rendered.encode("utf-8"), "text/html; charset=utf-8")
            return

        if path == "/api/models":
            self._send_json(200, {"models": list_library_models()})
            return

        if path.startswith("/api/models/"):
            raw_name = path.removeprefix("/api/models/")
            decoded_name = unquote(raw_name)
            if (
                not raw_name
                or not decoded_name
                or "/" in raw_name
                or "\\" in raw_name
                or ".." in raw_name
                or "/" in decoded_name
                or "\\" in decoded_name
                or ".." in decoded_name
                or "\x00" in decoded_name
            ):
                self._send_json(400, {"ok": False, "error": "Invalid model name"})
                return
            try:
                src = get_library_model_source(decoded_name)
                self._send_json(200, {"name": decoded_name, "source": src})
            except FileNotFoundError as exc:
                self._send_json(404, {"error": str(exc)})
            return

        if path == "/api/solvers":
            self._send_json(200, {"solvers": DEFAULT_REGISTRY.list_solvers()})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {path}"})

    def do_POST(self) -> None:
        if not self._validate_host():
            return
        if not self._validate_origin():
            return
        if not self._validate_token():
            return
        if not self._validate_json_content_type():
            return

        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except ValueError:
            self._send_json(400, {"ok": False, "error": "Invalid Content-Length header"})
            return
        if length < 0:
            self._send_json(400, {"ok": False, "error": "Negative Content-Length header"})
            return
        if length > MAX_REQUEST_BODY_BYTES:
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"ok": False, "error": f"Request body exceeds maximum size of {MAX_REQUEST_BODY_BYTES} bytes"},
            )
            return

        body = self.rfile.read(length) if length > 0 else b"{}"
        try:
            decoded = body.decode("utf-8")
        except UnicodeDecodeError:
            self._send_json(400, {"ok": False, "error": "Request body must be valid UTF-8"})
            return

        try:
            payload = json.loads(decoded)
        except (json.JSONDecodeError, RecursionError, ValueError):
            self._send_json(400, {"ok": False, "error": "Invalid JSON body"})
            return

        if not isinstance(payload, dict):
            self._send_json(400, {"ok": False, "error": "Request body must be a JSON object"})
            return

        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/run":
            status, data = handle_run_request(payload)
            self._send_json(status, data)
            return

        if path == "/api/export":
            status, data = handle_export_request(payload)
            self._send_json(status, data)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {path}"})


def create_studio_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    allowed_hosts: Optional[Iterable[str]] = None,
    allow_remote: bool = False,
) -> StudioHTTPServer:
    if not allow_remote and not _is_loopback_host(host):
        raise OpenGAMSError(
            f"Refusing to bind OpenGAMS Studio to non-loopback host {host!r} "
            "without allow_remote=True (--allow-remote)."
        )
    bind_host = host.strip()
    if bind_host.startswith("[") and bind_host.endswith("]"):
        bind_host = bind_host[1:-1]
    server_cls = StudioHTTPServerV6 if _is_ipv6_host(bind_host) else StudioHTTPServer
    server = server_cls(
        (bind_host, port),
        StudioRequestHandler,
        allowed_hosts=allowed_hosts,
    )
    bound_port = int(server.server_address[1])
    norm_req = bind_host.lower()
    if norm_req and norm_req not in ("0.0.0.0", "::", *LOOPBACK_HOSTS):
        fmt_req = f"[{norm_req}]" if ":" in norm_req else norm_req
        server.allowed_hosts.add(f"{fmt_req}:{bound_port}")
        if bound_port == 80:
            server.allowed_hosts.add(fmt_req)
    return server


def run_studio_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
    allow_remote: bool = False,
    allowed_hosts: Optional[Iterable[str]] = None,
) -> None:
    server = create_studio_server(
        host=host,
        port=port,
        allowed_hosts=allowed_hosts,
        allow_remote=allow_remote,
    )
    actual_port = int(server.server_address[1])
    norm_host = host.strip().strip("[]")
    display_host = f"[{norm_host}]" if ":" in norm_host else norm_host
    url = f"http://{display_host}:{actual_port}"
    if allow_remote and not _is_loopback_host(host):
        print(
            "WARNING: OpenGAMS Studio is bound to a non-loopback interface "
            f"({display_host}:{actual_port}). Only expose Studio on trusted networks!"
        )
        print(f"Session token (X-OpenGAMS-Token): {server.session_token}")
        if norm_host in ("0.0.0.0", "::") and not allowed_hosts:
            print(
                "Note: Wildcard bind without --allowed-host only allows loopback Host headers. "
                "Pass --allowed-host <hostname> to allow remote Host headers."
            )
        elif allowed_hosts:
            print(f"Allowed Host headers: {', '.join(sorted(server.allowed_hosts))}")
    print(f"OpenGAMS Studio & MIRO running at {url}  (Press Ctrl+C to stop)")
    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down OpenGAMS Studio.")
    finally:
        server.server_close()
