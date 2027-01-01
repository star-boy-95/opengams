"""Comprehensive security, functional, accessibility, and regression tests for
the dedicated ``opengams manage`` local runner UI (``opengams/manage/web.py``).
"""

from __future__ import annotations

import ast
import base64
import http.client
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from unittest import mock

from opengams.errors import OpenGAMSError
from opengams.manage.web import (
    SESSION_TOKEN_HEADER,
    SESSION_TOKEN_PLACEHOLDER,
    ManageWebApp,
    _compute_manifest_sha256_fallback,
    _extract_badge_and_caveats,
    create_manage_server,
)
from opengams.studio.server import handle_run_request as studio_handle_run_request


REPO_ROOT = Path(__file__).resolve().parent.parent
MANAGE_STATIC_DIR = REPO_ROOT / "opengams" / "manage" / "static"
STUDIO_SERVER_PATH = REPO_ROOT / "opengams" / "studio" / "server.py"

VOID_ELEMENTS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)


@dataclass
class _FakeCheck:
    name: str
    status: str
    summary: str
    detail: str = ""
    fix: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "summary": self.summary,
            "detail": self.detail,
            "fix": self.fix,
        }


@dataclass
class _FakeDoctorReport:
    checks: list[_FakeCheck]
    ok: bool
    ready_for_manage: bool
    platform_info: dict[str, str] = field(default_factory=lambda: {"os": "test"})
    elapsed_seconds: float = 0.05

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "ready_for_manage": self.ready_for_manage,
            "platform_info": self.platform_info,
            "elapsed_seconds": self.elapsed_seconds,
            "checks": [c.to_dict() for c in self.checks],
        }


class _FakePreflightError(OpenGAMSError):
    def __init__(self, report: _FakeDoctorReport) -> None:
        self.report = report
        super().__init__("Preflight failed: missing IPOPT")


def _make_sample_project(root: Path) -> Path:
    project = root / "my_manage_project"
    (project / "model").mkdir(parents=True)
    (project / "runs").mkdir(parents=True)
    (project / "inputs").mkdir(parents=True)

    (project / "model" / "run.gms").write_text(
        "* synthetic test model\nScalar x / 1 /;\n", encoding="utf-8"
    )
    (project / "model" / "helper.inc").write_text(
        "* helper include\n", encoding="utf-8"
    )
    manifest = _compute_manifest_sha256_fallback(project / "model")
    (project / "project.json").write_text(
        json.dumps(
            {
                "upstream_repo": "worldbank/MANAGE-WB",
                "pinned_commit": "4de012a",
                "manifest_sha256": manifest,
                "country": "GHA",
                "countries": ["GHA", "SYN"],
                "start_year": 2015,
                "end_year": 2050,
                "scenarios": ["none", "numtest"],
                "available_scenarios": ["none", "numtest", "tariff_cut"],
            }
        ),
        encoding="utf-8",
    )
    return project


def _ok_preflight(**_kwargs: Any) -> _FakeDoctorReport:
    return _FakeDoctorReport(
        checks=[
            _FakeCheck("python", "ok", "Python 3.12"),
            _FakeCheck("ipopt", "ok", "Bundled libipopt ready"),
            _FakeCheck("openpyxl", "ok", "openpyxl 3.1 available"),
            _FakeCheck("disk_space", "ok", "20 GB free"),
        ],
        ok=True,
        ready_for_manage=True,
    )


def _failing_preflight(**_kwargs: Any) -> _FakeDoctorReport:
    report = _FakeDoctorReport(
        checks=[
            _FakeCheck("python", "ok", "Python 3.12"),
            _FakeCheck(
                "ipopt",
                "fail",
                "IPOPT solver library not found",
                fix='pip install "opengams[manage]"',
            ),
            _FakeCheck(
                "openpyxl",
                "fail",
                "openpyxl is not installed",
                fix='pip install "opengams[excel]"',
            ),
        ],
        ok=False,
        ready_for_manage=False,
    )
    raise _FakePreflightError(report)


class _RunningServer:
    """Context manager running a ``ManageHTTPServer`` on an ephemeral loopback port."""

    def __init__(self, project_dir: Path, app: ManageWebApp | None = None) -> None:
        self.server = create_manage_server(project_dir, host="127.0.0.1", port=0, app=app)
        self.port = int(self.server.server_address[1])
        self.token = self.server.session_token
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> _RunningServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.server.shutdown()
        self.server.server_close()

    def request(
        self,
        method: str,
        path: str,
        *,
        body: bytes | dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        include_token: bool = True,
        include_origin: bool = True,
        content_type: str | None = "application/json",
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            req_headers: dict[str, str] = {"Host": f"127.0.0.1:{self.port}"}
            raw_body: bytes | None = None
            if isinstance(body, dict):
                raw_body = json.dumps(body).encode("utf-8")
            elif isinstance(body, bytes):
                raw_body = body

            if method.upper() in ("POST", "PUT", "PATCH", "DELETE"):
                if include_token:
                    req_headers[SESSION_TOKEN_HEADER] = self.token
                if include_origin:
                    req_headers["Origin"] = f"http://127.0.0.1:{self.port}"
                if content_type is not None:
                    req_headers["Content-Type"] = content_type

            if headers:
                req_headers.update(headers)

            conn.request(method, path, body=raw_body, headers=req_headers)
            resp = conn.getresponse()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            resp_body = resp.read()
            return resp.status, resp_headers, resp_body
        finally:
            conn.close()

    def json_request(
        self, method: str, path: str, **kwargs: Any
    ) -> tuple[int, dict[str, str], dict[str, Any]]:
        status, headers, raw = self.request(method, path, **kwargs)
        return status, headers, json.loads(raw.decode("utf-8"))


class TestManageUISecurity(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.project = _make_sample_project(self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_loopback_only_enforcement(self) -> None:
        for bad_host in ("0.0.0.0", "::", "192.168.1.5", "example.com", "10.0.0.1"):
            with self.assertRaises(OpenGAMSError):
                create_manage_server(self.project, host=bad_host, port=0)

        # Missing project directory rejected cleanly.
        with self.assertRaises(OpenGAMSError):
            ManageWebApp(self.root / "does_not_exist")

        # Loopback hosts allowed.
        srv = create_manage_server(self.project, host="127.0.0.1", port=0)
        srv.server_close()

    def test_csrf_host_origin_content_type_and_method_enforcement(self) -> None:
        called = False

        def _fake_run(*_a: Any, **_kw: Any) -> dict[str, Any]:
            nonlocal called
            called = True
            return {"status": "completed"}

        app = ManageWebApp(
            self.project, preflight_fn=_ok_preflight, run_project_fn=_fake_run
        )
        with _RunningServer(self.project, app=app) as srv:
            # 1. Bad Host header blocked on GET and POST
            st, _, data = srv.json_request(
                "GET", "/api/state", headers={"Host": "evil.example:8766"}
            )
            self.assertEqual(st, 403)
            self.assertIn("Host", data["error"])

            st, _, data = srv.json_request(
                "POST",
                "/api/run",
                body={"country": "GHA"},
                headers={"Host": "evil.example:8766"},
            )
            self.assertEqual(st, 403)

            # 2. Bad Origin blocked on POST
            for bad_origin in ("https://evil.example", "http://evil.example:8766", "null", ""):
                st, _, data = srv.json_request(
                    "POST",
                    "/api/run",
                    body={"country": "GHA"},
                    headers={"Origin": bad_origin},
                )
                self.assertEqual(st, 403, f"Origin {bad_origin!r} should be blocked")
                self.assertIn("Origin", data["error"])

            # 3. Cross-origin Referer and Sec-Fetch-Site blocked
            st, _, _ = srv.json_request(
                "POST",
                "/api/run",
                body={"country": "GHA"},
                include_origin=False,
                headers={"Referer": "https://attacker.example/csrf.html"},
            )
            self.assertEqual(st, 403)

            st, _, _ = srv.json_request(
                "POST",
                "/api/run",
                body={"country": "GHA"},
                headers={"Sec-Fetch-Site": "cross-site"},
            )
            self.assertEqual(st, 403)

            # 4. Missing or wrong CSRF token blocked
            st, _, data = srv.json_request(
                "POST", "/api/run", body={"country": "GHA"}, include_token=False
            )
            self.assertEqual(st, 403)
            self.assertIn(SESSION_TOKEN_HEADER, data["error"])

            st, _, _ = srv.json_request(
                "POST",
                "/api/run",
                body={"country": "GHA"},
                headers={SESSION_TOKEN_HEADER: "wrong-token"},
            )
            self.assertEqual(st, 403)

            # 5. Non-JSON Content-Type rejected (415)
            for bad_ct in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data"):
                st, _, _ = srv.json_request(
                    "POST",
                    "/api/run",
                    body=b'{"country":"GHA"}',
                    content_type=bad_ct,
                )
                self.assertEqual(st, 415, f"Content-Type {bad_ct!r} should return 415")

            # 6. Unsupported HTTP methods rejected (405)
            for method in ("PUT", "PATCH", "DELETE"):
                st, _, _ = srv.json_request(method, "/api/run", body={"country": "GHA"})
                self.assertEqual(st, 405)

            # 7. Security headers present on HTML and API responses
            st, hdrs, html_bytes = srv.request("GET", "/")
            self.assertEqual(st, 200)
            self.assertEqual(hdrs.get("x-frame-options"), "DENY")
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
            self.assertEqual(hdrs.get("cache-control"), "no-store")
            self.assertIn("script-src 'self'", hdrs.get("content-security-policy", ""))
            self.assertNotIn("unsafe-inline", hdrs.get("content-security-policy", ""))
            html_text = html_bytes.decode("utf-8")
            self.assertNotIn(SESSION_TOKEN_PLACEHOLDER, html_text)
            self.assertIn(srv.token, html_text)

            # 8. No arbitrary shell/code execution endpoints exist
            for bad_endpoint in ("/api/exec", "/api/shell", "/api/eval", "/api/code"):
                st, _, _ = srv.json_request("POST", bad_endpoint, body={"cmd": "whoami"})
                self.assertEqual(st, 404)

            self.assertFalse(called, "run_project_fn must never have been invoked")

    def test_refusal_before_pinned_hash_consent_and_hash_change_invalidation(self) -> None:
        run_calls: list[dict[str, Any]] = []

        def _fake_run(project_dir: Path, **kwargs: Any) -> dict[str, Any]:
            run_calls.append({"project_dir": project_dir, **kwargs})
            rdir = project_dir / "runs" / "20261225-130000-GHA-aaa111"
            rdir.mkdir(parents=True, exist_ok=True)
            return {"run_id": rdir.name, "run_dir": str(rdir), "status": "completed"}

        app = ManageWebApp(
            self.project, preflight_fn=_ok_preflight, run_project_fn=_fake_run
        )
        with _RunningServer(self.project, app=app) as srv:
            # 1. Refused before consent
            st, _, data = srv.json_request(
                "POST",
                "/api/run",
                body={"country": "GHA", "to_year": 2030, "scenarios": ["none"]},
            )
            self.assertEqual(st, 403)
            self.assertEqual(data["code"], "CONSENT_REQUIRED")
            self.assertEqual(len(run_calls), 0)

            # 2. Fetch live trust metadata
            st, _, trust_resp = srv.json_request("GET", "/api/trust")
            self.assertEqual(st, 200)
            self.assertFalse(trust_resp["trust"]["trusted"])
            commit = trust_resp["trust"]["pinned_commit"]
            live_hash = trust_resp["trust"]["manifest_sha256"]

            # 3. Unconfirmed or mismatched hash consent rejected
            st, _, _ = srv.json_request(
                "POST",
                "/api/trust/grant",
                body={
                    "pinned_commit": commit,
                    "manifest_sha256": live_hash,
                    "confirmed": False,
                },
            )
            self.assertEqual(st, 400)

            st, _, mismatch = srv.json_request(
                "POST",
                "/api/trust/grant",
                body={
                    "pinned_commit": commit,
                    "manifest_sha256": "0" * 64,
                    "confirmed": True,
                },
            )
            self.assertEqual(st, 409)
            self.assertEqual(mismatch["code"], "MANIFEST_MISMATCH")

            # 4. Grant consent for exact pinned commit + manifest hash
            st, _, granted = srv.json_request(
                "POST",
                "/api/trust/grant",
                body={
                    "pinned_commit": commit,
                    "manifest_sha256": live_hash,
                    "confirmed": True,
                },
            )
            self.assertEqual(st, 200)
            self.assertTrue(granted["trust"]["trusted"])

            # 5. Tamper with an included model file (.inc) -> consent MUST invalidate immediately!
            (self.project / "model" / "helper.inc").write_text(
                "* tampered include\n", encoding="utf-8"
            )
            st, _, blocked = srv.json_request(
                "POST",
                "/api/run",
                body={"country": "GHA", "to_year": 2030, "scenarios": ["none"]},
            )
            self.assertEqual(st, 403)
            self.assertEqual(blocked["code"], "CONSENT_REQUIRED")
            self.assertNotEqual(blocked["trust"]["manifest_sha256"], live_hash)
            self.assertEqual(len(run_calls), 0)

            # 6. Re-grant for new hash, then revoke -> blocked again
            new_hash = blocked["trust"]["manifest_sha256"]
            st, _, _ = srv.json_request(
                "POST",
                "/api/trust/grant",
                body={"pinned_commit": commit, "manifest_sha256": new_hash, "confirmed": True},
            )
            self.assertEqual(st, 200)

            st, _, revoked = srv.json_request("POST", "/api/trust/revoke", body={})
            self.assertEqual(st, 200)
            self.assertFalse(revoked["trust"]["trusted"])

            st, _, blocked2 = srv.json_request(
                "POST",
                "/api/run",
                body={"country": "GHA", "to_year": 2030, "scenarios": ["none"]},
            )
            self.assertEqual(st, 403)
            self.assertEqual(len(run_calls), 0)

    def test_worker_trust_callback_refuses_tampered_manifest_and_trust_model_false(self) -> None:
        observed: dict[str, Any] = {}

        def _probing_runner(
            _project_dir: Path,
            *,
            trust_model: bool = True,
            trust_callback: Any = None,
            **_kwargs: Any,
        ) -> dict[str, Any]:
            observed["trust_model"] = trust_model
            observed["cb_with_tampered_prompt"] = trust_callback(
                {"pinned_commit": "4de012a", "manifest_sha256": "f" * 64}
            )
            observed["cb_with_empty"] = trust_callback({})
            if not observed["cb_with_tampered_prompt"]:
                raise OpenGAMSError("Refused tampered manifest")
            return {"status": "completed"}

        app = ManageWebApp(
            self.project, preflight_fn=_ok_preflight, run_project_fn=_probing_runner
        )
        with _RunningServer(self.project, app=app) as srv:
            _, _, tr = srv.json_request("GET", "/api/trust")
            st, _, _ = srv.json_request(
                "POST",
                "/api/trust/grant",
                body={
                    "pinned_commit": tr["trust"]["pinned_commit"],
                    "manifest_sha256": tr["trust"]["manifest_sha256"],
                    "confirmed": True,
                },
            )
            self.assertEqual(st, 200)

            st, _, started = srv.json_request(
                "POST",
                "/api/run",
                body={"country": "GHA", "to_year": 2030, "scenarios": ["none"]},
            )
            self.assertEqual(st, 202)
            run_id = started["run_id"]
            deadline = time.monotonic() + 5.0
            final_run: dict[str, Any] = {}
            while time.monotonic() < deadline:
                _, _, polled = srv.json_request("GET", f"/api/runs/{run_id}/status")
                final_run = polled["run"]
                if final_run["status"] in ("completed", "failed"):
                    break
                time.sleep(0.05)

            self.assertIs(observed["trust_model"], False)
            self.assertIs(observed["cb_with_tampered_prompt"], False)
            self.assertIs(observed["cb_with_empty"], False)
            self.assertEqual(final_run["status"], "failed")
            self.assertIn("tampered", str(final_run["error"]).lower())

    def test_path_traversal_and_symlink_blocking(self) -> None:
        outside_secret = self.root / "outside_secret.xlsx"
        outside_secret.write_bytes(b"PK\x03\x04secret-outside")

        # Create a past run containing a symlink escaping project_dir and a disallowed file
        run_dir = self.project / "runs" / "20261225-120000-GHA-run1"
        run_dir.mkdir(parents=True)
        (run_dir / "secret.txt").write_text("private", encoding="utf-8")
        symlink_xlsx = run_dir / "results_summary.xlsx"
        os.symlink(outside_secret, symlink_xlsx)

        symlink_input = self.project / "inputs" / "escape.xlsx"
        os.symlink(outside_secret, symlink_input)

        app = ManageWebApp(
            self.project,
            preflight_fn=_ok_preflight,
            validate_sam_fn=lambda p: {"valid": True, "summary": f"ok {p}"},
        )
        with _RunningServer(self.project, app=app) as srv:
            # Traversal in /api/runs/<id>/...
            for bad_url in (
                "/api/runs/../project.json/status",
                "/api/runs/%2e%2e/status",
                "/api/runs/..%2fetc/summary",
                "/api/runs/20261225-120000-GHA-run1/download/..%2f..%2fproject.json",
                "/api/runs/20261225-120000-GHA-run1/download/%2e%2e%2fproject.json",
            ):
                st, _, _ = srv.json_request("GET", bad_url)
                self.assertEqual(st, 400, f"Expected 400 for traversal URL {bad_url}")

            # Non-allowlisted filename in download blocked (403)
            st, _, _ = srv.json_request(
                "GET", "/api/runs/20261225-120000-GHA-run1/download/secret.txt"
            )
            self.assertEqual(st, 403)

            # Symlink escaping project_dir inside run folder blocked (400)
            st, _, data = srv.json_request(
                "GET", "/api/runs/20261225-120000-GHA-run1/download/results_summary.xlsx"
            )
            self.assertEqual(st, 400)
            self.assertIn("symlink", data["error"].lower())

            # In-run symlink pointing to a non-allowlisted file *inside* run_dir ALSO blocked (400)
            in_run_secret = run_dir / "work" / "secret.txt"
            in_run_secret.parent.mkdir(parents=True, exist_ok=True)
            in_run_secret.write_text("internal-secret", encoding="utf-8")
            in_run_symlink = run_dir / "summary.md"
            os.symlink(in_run_secret, in_run_symlink)
            st, _, in_run_data = srv.json_request(
                "GET", "/api/runs/20261225-120000-GHA-run1/download/summary.md"
            )
            self.assertEqual(st, 400)
            self.assertIn("symlink", in_run_data["error"].lower())

            # Static asset traversal returns 404
            st, _, _ = srv.json_request("GET", "/static/../../pyproject.toml")
            self.assertEqual(st, 404)

            # Traversal and symlink escape in /api/sam/validate blocked
            for bad_sam in (
                "../outside_secret.xlsx",
                "/etc/passwd",
                str(outside_secret),
                "inputs/escape.xlsx",
                "inputs/../../outside_secret.xlsx",
            ):
                st, _, _ = srv.json_request(
                    "POST", "/api/sam/validate", body={"sam_path": bad_sam}
                )
                self.assertEqual(st, 400, f"Expected 400 for bad sam_path {bad_sam!r}")

            # Bad upload filename traversal & non-ZIP payload rejected
            st, _, _ = srv.json_request(
                "POST",
                "/api/sam/validate",
                body={
                    "filename": "../../evil.xlsx",
                    "content_base64": base64.b64encode(b"PK\x03\x04fake").decode("ascii"),
                },
            )
            self.assertEqual(st, 400)

            st, _, non_zip = srv.json_request(
                "POST",
                "/api/sam/validate",
                body={
                    "filename": "not_an_xlsx.xlsx",
                    "content_base64": base64.b64encode(b"plain text not zip").decode("ascii"),
                },
            )
            self.assertEqual(st, 400)
            self.assertIn("zip", non_zip["error"].lower())

            # Structured parameter injection / arbitrary code fields rejected on /api/run
            for bad_payload in (
                {"country": "GHA\n$call evil", "to_year": 2030, "scenarios": ["none"]},
                {"country": "GHA", "to_year": True, "scenarios": ["none"]},
                {"country": "GHA", "to_year": 2030, "scenarios": ["none; $call id"]},
                {"country": "GHA", "to_year": 2030, "scenarios": ["none"], "source": "Scalar a /1/;"},
                {"country": "GHA", "to_year": 2030, "scenarios": ["none"], "sam_path": "../outside_secret.xlsx"},
            ):
                st, _, _ = srv.json_request("POST", "/api/run", body=bad_payload)
                self.assertEqual(st, 400, f"Expected 400 for payload {bad_payload!r}")

            # Symlink inside model/ directory is refused cleanly instead of hashed
            evil_model_link = self.project / "model" / "evil.gms"
            os.symlink(outside_secret, evil_model_link)
            st, _, sym_err = srv.json_request("GET", "/api/trust")
            self.assertEqual(st, 400)
            self.assertIn("symlink", sym_err["error"].lower())
            evil_model_link.unlink()

    def test_injectable_adapters_for_setup_trust_and_reports(self) -> None:
        reports_called: list[Path] = []
        trust_store: dict[str, Any] = {"trusted": False}

        @dataclass
        class _FakeProject:
            project_dir: Path
            upstream_repo: str = "worldbank/MANAGE-WB"
            pinned_commit: str = "4de012a"
            manifest_sha256: str = "abc123"
            country: str = "SYN"
            countries: tuple[str, ...] = ("SYN", "GHA")
            start_year: int = 2020
            end_year: int = 2035
            scenarios: tuple[str, ...] = ("none",)
            available_scenarios: tuple[str, ...] = ("none", "numtest")

        def _check_trust(
            _pdir: Path, *, pinned_commit: str, manifest_sha256: str, **_kw: Any
        ) -> dict[str, Any]:
            return {
                "trusted": trust_store["trusted"],
                "pinned_commit": pinned_commit,
                "manifest_sha256": manifest_sha256,
                "exec_directives": ["execute 'gdxxrw ...'"],
                "reason": "" if trust_store["trusted"] else "Consent needed",
            }

        def _grant_trust(_pdir: Path, **_kw: Any) -> None:
            trust_store["trusted"] = True

        def _fake_run(project_dir: Path, **_kw: Any) -> dict[str, Any]:
            rdir = project_dir / "runs" / "20261225-140000-SYN-xyz999"
            rdir.mkdir(parents=True, exist_ok=True)
            return {
                "run_id": rdir.name,
                "run_dir": str(rdir),
                "status": "completed",
                "checks": {"overall_status": "PASS", "checks": [], "caveats": []},
            }

        def _fake_reports(run_dir: Path, *_args: Any, **_kw: Any) -> dict[str, Any]:
            reports_called.append(run_dir)
            (run_dir / "results_summary.xlsx").write_bytes(b"PK\x03\x04generated")
            return {"excel_path": str(run_dir / "results_summary.xlsx")}

        app = ManageWebApp(
            self.project,
            preflight_fn=_ok_preflight,
            load_project_fn=lambda p: _FakeProject(p),
            check_trust_fn=_check_trust,
            grant_trust_fn=_grant_trust,
            run_project_fn=_fake_run,
            generate_reports_fn=_fake_reports,
        )
        with _RunningServer(self.project, app=app) as srv:
            st, _, state = srv.json_request("GET", "/api/state")
            self.assertEqual(st, 200)
            self.assertEqual(state["project"]["country"], "SYN")
            self.assertEqual(state["trust"]["exec_directives"], ["execute 'gdxxrw ...'"])

            st, _, _ = srv.json_request(
                "POST",
                "/api/trust/grant",
                body={
                    "pinned_commit": state["trust"]["pinned_commit"],
                    "manifest_sha256": state["trust"]["manifest_sha256"],
                    "confirmed": True,
                },
            )
            self.assertEqual(st, 200)

            st, _, started = srv.json_request(
                "POST",
                "/api/run",
                body={"country": "SYN", "to_year": 2035, "scenarios": ["none"]},
            )
            self.assertEqual(st, 202)
            run_id = started["run_id"]
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                _, _, polled = srv.json_request("GET", f"/api/runs/{run_id}/status")
                if polled["run"]["status"] == "completed":
                    break
                time.sleep(0.05)

            self.assertEqual(len(reports_called), 1)
            self.assertIn("results_summary.xlsx", polled["run"]["artifacts"])


class TestManageUIFunctionalFlows(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.project = _make_sample_project(self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_preflight_block_state_and_run_refusal(self) -> None:
        called = False

        def _fake_run(*_a: Any, **_kw: Any) -> dict[str, Any]:
            nonlocal called
            called = True
            return {"status": "completed"}

        app = ManageWebApp(
            self.project, preflight_fn=_failing_preflight, run_project_fn=_fake_run
        )
        with _RunningServer(self.project, app=app) as srv:
            st, _, state = srv.json_request("GET", "/api/state")
            self.assertEqual(st, 200)
            self.assertFalse(state["preflight"]["ready"])
            checks_by_name = {c["name"]: c for c in state["preflight"]["checks"]}
            self.assertEqual(checks_by_name["ipopt"]["status"], "fail")
            self.assertIn("opengams[manage]", checks_by_name["ipopt"]["fix"])

            # Even after granting trust, /api/run MUST refuse with 412 PREFLIGHT_FAILED
            commit = state["trust"]["pinned_commit"]
            live_hash = state["trust"]["manifest_sha256"]
            st, _, _ = srv.json_request(
                "POST",
                "/api/trust/grant",
                body={"pinned_commit": commit, "manifest_sha256": live_hash, "confirmed": True},
            )
            self.assertEqual(st, 200)

            st, _, run_resp = srv.json_request(
                "POST",
                "/api/run",
                body={"country": "GHA", "to_year": 2050, "scenarios": ["none", "numtest"]},
            )
            self.assertEqual(st, 412)
            self.assertEqual(run_resp["code"], "PREFLIGHT_FAILED")
            self.assertFalse(called)

    def test_live_run_progress_single_run_lock_summary_caveats_and_excel_download(self) -> None:
        gate = threading.Event()
        started = threading.Event()
        excel_bytes = b"PK\x03\x04fake-excel-workbook-bytes"
        summary_html = "<!doctype html><html><body><h1>Summary</h1></body></html>"

        def _fake_run(
            project_dir: Path,
            *,
            country: str,
            to_year: int,
            scenarios: tuple[str, ...],
            progress_callback: Any = None,
            sam_sensitivity: bool = False,
            **_kwargs: Any,
        ) -> dict[str, Any]:
            rdir = project_dir / "runs" / f"20261225-131500-{country}-abc123"
            rdir.mkdir(parents=True, exist_ok=True)
            if progress_callback:
                progress_callback(
                    {
                        "step": "baseline",
                        "step_index": 2,
                        "total_steps": 4,
                        "year": 2025,
                        "pct": 45.0,
                        "message": "Solved baseline year 2025",
                        "run_dir": str(rdir),
                    }
                )
            started.set()
            gate.wait(timeout=5)
            if progress_callback:
                progress_callback(
                    {
                        "step": "scenario:numtest",
                        "step_index": 4,
                        "total_steps": 4,
                        "year": to_year,
                        "pct": 95.0,
                        "message": f"Solved numtest through {to_year}",
                        "run_dir": str(rdir),
                    }
                )

            verification = {
                "overall_status": "WARN",
                "checks": [
                    {
                        "name": "years_solved",
                        "title": "All target years solved",
                        "status": "pass",
                        "summary": f"Solved 2015..{to_year} cleanly",
                    },
                    {
                        "name": "numtest_homogeneity",
                        "title": "Numtest homogeneity",
                        "status": "pass",
                        "summary": "Real GDP unchanged (< 1e-9)",
                    },
                ],
                "caveats": [
                    {
                        "code": "AUX_SUBMODEL_INFEASIBLE",
                        "severity": "do_not_use",
                        "scope": "m_ghgInv",
                        "title": "Do Not Use GHG Inventory",
                        "message": "Auxiliary sub-model m_ghgInv did not converge; do not use GHG outputs.",
                    }
                ],
            }
            (rdir / "verification.json").write_text(json.dumps(verification), encoding="utf-8")
            (rdir / "provenance.json").write_text(
                json.dumps(
                    {
                        "country": country,
                        "to_year": to_year,
                        "scenarios": list(scenarios),
                        "sam_sensitivity": sam_sensitivity,
                        "pinned_commit": "4de012a",
                    }
                ),
                encoding="utf-8",
            )
            (rdir / "results_summary.xlsx").write_bytes(excel_bytes)
            (rdir / "summary.md").write_text("# Run Summary\nAll core checks passed.\n", encoding="utf-8")
            (rdir / "summary.html").write_text(summary_html, encoding="utf-8")
            return {
                "run_id": rdir.name,
                "run_dir": str(rdir),
                "status": "completed",
                "checks": verification,
            }

        app = ManageWebApp(
            self.project, preflight_fn=_ok_preflight, run_project_fn=_fake_run
        )
        with _RunningServer(self.project, app=app) as srv:
            # Grant consent first
            _, _, tr = srv.json_request("GET", "/api/trust")
            st, _, _ = srv.json_request(
                "POST",
                "/api/trust/grant",
                body={
                    "pinned_commit": tr["trust"]["pinned_commit"],
                    "manifest_sha256": tr["trust"]["manifest_sha256"],
                    "confirmed": True,
                },
            )
            self.assertEqual(st, 200)

            # Start run
            st, _, start_resp = srv.json_request(
                "POST",
                "/api/run",
                body={
                    "country": "GHA",
                    "to_year": 2040,
                    "scenarios": ["none", "numtest"],
                    "sam_sensitivity": True,
                },
            )
            self.assertEqual(st, 202)
            run_id = start_resp["run_id"]
            self.assertTrue(started.wait(timeout=5))

            # Concurrent second run blocked by single-active-run lock (409)
            st2, _, busy = srv.json_request(
                "POST",
                "/api/run",
                body={"country": "GHA", "to_year": 2040, "scenarios": ["none"]},
            )
            self.assertEqual(st2, 409)
            self.assertEqual(busy["code"], "RUN_IN_PROGRESS")

            # Live progress polling reports step, year, pct, and log tail
            st, _, status_resp = srv.json_request("GET", f"/api/runs/{run_id}/status")
            self.assertEqual(st, 200)
            live = status_resp["run"]
            self.assertEqual(live["status"], "running")
            self.assertEqual(live["step"], "baseline")
            self.assertEqual(live["year"], 2025)
            self.assertAlmostEqual(live["progress_pct"], 45.0)
            self.assertTrue(any("2025" in line for line in live["log_tail"]))

            # Release run to finish
            gate.set()
            deadline = time.monotonic() + 5.0
            final_run: dict[str, Any] = {}
            while time.monotonic() < deadline:
                _, _, polled = srv.json_request("GET", f"/api/runs/{run_id}/status")
                final_run = polled["run"]
                if final_run["status"] in ("completed", "failed"):
                    break
                time.sleep(0.05)

            self.assertEqual(final_run["status"], "completed")
            self.assertEqual(final_run["badge"], "WARN")
            self.assertEqual(final_run["progress_pct"], 100.0)
            canonical_id = final_run["canonical_run_id"]

            # Past runs list includes the completed run
            st, _, runs_resp = srv.json_request("GET", "/api/runs")
            self.assertEqual(st, 200)
            run_ids = [r["run_id"] for r in runs_resp["runs"]]
            self.assertIn(canonical_id, run_ids)

            # One-page summary includes checks, prominent DO NOT USE caveat, and Excel link
            st, _, sum_resp = srv.json_request("GET", f"/api/runs/{canonical_id}/summary")
            self.assertEqual(st, 200)
            summary = sum_resp["summary"]
            self.assertEqual(summary["badge"], "WARN")
            self.assertEqual(len(summary["checks"]), 2)
            self.assertEqual(summary["caveats"][0]["severity"], "DO NOT USE")
            self.assertIn("m_ghgInv", summary["caveats"][0]["message"])
            self.assertTrue(summary["has_excel"])
            self.assertIn("results_summary.xlsx", summary["artifacts"])

            # Download Excel workbook
            dl_url = summary["artifacts"]["results_summary.xlsx"]
            st, hdrs, raw_xlsx = srv.request("GET", dl_url)
            self.assertEqual(st, 200)
            self.assertEqual(raw_xlsx, excel_bytes)
            self.assertIn("attachment", hdrs.get("content-disposition", ""))
            self.assertIn("spreadsheetml", hdrs.get("content-type", ""))

            # Download summary.html served with strict sandbox CSP
            st, hdrs, raw_html = srv.request("GET", summary["artifacts"]["summary.html"])
            self.assertEqual(st, 200)
            self.assertEqual(raw_html.decode("utf-8"), summary_html)
            self.assertIn("sandbox", hdrs.get("content-security-policy", ""))
            self.assertIn("default-src 'none'", hdrs.get("content-security-policy", ""))

    def test_sam_validator_endpoint_upload_and_relative_path(self) -> None:
        validated_paths: list[Path] = []

        def _fake_validate(path: Path) -> dict[str, Any]:
            validated_paths.append(path)
            if "bad_syn" in path.name:  # an upload gets a random hex suffix
                return {
                    "valid": False,
                    "country_code": "SYN",
                    "account_count": 5,
                    "max_imbalance": 12.5,
                    "issues": [
                        {
                            "severity": "error",
                            "code": "ROW_COL_MISMATCH",
                            "sheet": "SAM",
                            "location": "Row 4 / Col 4",
                            "account": "agr",
                            "message": "Row sum (100.0) does not equal column sum (87.5) for account 'agr'.",
                            "suggestion": "Check intermediate sales or taxes for agriculture.",
                        },
                        {
                            "severity": "warning",
                            "code": "ZERO_ACCOUNT",
                            "sheet": "SAM",
                            "account": "unused",
                            "message": "Account 'unused' has zero total.",
                        },
                    ],
                }
            return {
                "valid": True,
                "country_code": "SYN",
                "account_count": 6,
                "max_imbalance": 0.0,
                "issues": [],
            }

        app = ManageWebApp(
            self.project, preflight_fn=_ok_preflight, validate_sam_fn=_fake_validate
        )
        with _RunningServer(self.project, app=app) as srv:
            # 1. Scoped base64 .xlsx upload (valid)
            fake_xlsx = b"PK\x03\x04valid-sam-workbook"
            st, _, resp = srv.json_request(
                "POST",
                "/api/sam/validate",
                body={
                    "filename": "testland_sam.xlsx",
                    "content_base64": base64.b64encode(fake_xlsx).decode("ascii"),
                },
            )
            self.assertEqual(st, 200)
            val = resp["validation"]
            self.assertTrue(val["valid"])
            self.assertTrue(val["sam_path"].startswith("inputs/uploads/"))
            stored_file = self.project / val["sam_path"]
            self.assertTrue(stored_file.is_file())
            self.assertEqual(stored_file.read_bytes(), fake_xlsx)

            # 2. Relative project path with validation errors + warnings
            bad_sam = self.project / "inputs" / "bad_syn_sam.xlsx"
            bad_sam.write_bytes(b"PK\x03\x04unbalanced-sam")
            st, _, resp2 = srv.json_request(
                "POST",
                "/api/sam/validate",
                body={"sam_path": "inputs/bad_syn_sam.xlsx"},
            )
            self.assertEqual(st, 200)
            val2 = resp2["validation"]
            self.assertFalse(val2["valid"])
            self.assertEqual(len(val2["issues"]), 1)
            self.assertEqual(len(val2["warnings"]), 1)
            self.assertIn("agr", val2["issues"][0]["message"])
            self.assertEqual(len(validated_paths), 2)

            data = (Path(__file__).with_name("fixtures") / "trade1900.xls").read_bytes()
            for raw, expected in ((fake_xlsx, 400), (data, 200)):
                st, _, resp = srv.json_request("POST", "/api/sam/validate", body={
                    "filename": "accounts.XLS", "content_base64": base64.b64encode(raw).decode("ascii"),
                })
                self.assertEqual(st, expected)
            uploaded = self.project / resp["validation"]["sam_path"]
            self.assertEqual(uploaded.suffix, ".xls")
            self.assertEqual(uploaded.read_bytes(), data)


class _DOMNode:
    def __init__(self, tag: str, attrs: dict[str, str], parent: _DOMNode | None = None) -> None:
        self.tag = tag
        self.attrs = attrs
        self.parent = parent
        self.children: list[_DOMNode] = []
        self.text_parts: list[str] = []

    def text_content(self) -> str:
        parts = list(self.text_parts)
        for child in self.children:
            if child.attrs.get("aria-hidden") == "true":
                continue
            parts.append(child.text_content())
        return "".join(parts).strip()

    def iter_all(self):
        yield self
        for child in self.children:
            yield from child.iter_all()


class _SimpleHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _DOMNode("#document", {})
        self.stack: list[_DOMNode] = [self.root]
        self.errors: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): ("" if v is None else v) for k, v in attrs}
        node = _DOMNode(tag.lower(), attr_map, parent=self.stack[-1])
        self.stack[-1].children.append(node)
        if tag.lower() not in VOID_ELEMENTS:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): ("" if v is None else v) for k, v in attrs}
        node = _DOMNode(tag.lower(), attr_map, parent=self.stack[-1])
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in VOID_ELEMENTS:
            return
        if len(self.stack) <= 1 or self.stack[-1].tag != tag_l:
            self.errors.append(f"Mismatched </{tag_l}> (open: {self.stack[-1].tag})")
            return
        self.stack.pop()

    def handle_data(self, data: str) -> None:
        self.stack[-1].text_parts.append(data)

    def all_nodes(self) -> list[_DOMNode]:
        return list(self.root.iter_all())[1:]


class TestManageUIAccessibilityAndStaticAssets(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = (MANAGE_STATIC_DIR / "index.html").read_text(encoding="utf-8")
        cls.css = (MANAGE_STATIC_DIR / "style.css").read_text(encoding="utf-8")
        cls.js = (MANAGE_STATIC_DIR / "app.js").read_text(encoding="utf-8")
        cls.parser = _SimpleHTMLParser()
        cls.parser.feed(cls.html)
        cls.parser.close()
        cls.nodes = cls.parser.all_nodes()
        cls.by_id = {n.attrs["id"]: n for n in cls.nodes if "id" in n.attrs}

    def test_valid_html_zero_external_cdns_and_safe_dom_rendering(self) -> None:
        self.assertEqual(self.parser.errors, [], f"HTML errors: {self.parser.errors}")
        self.assertEqual(len(self.parser.stack), 1, f"Unclosed tags: {[n.tag for n in self.parser.stack[1:]]}")

        ids = [n.attrs["id"] for n in self.nodes if "id" in n.attrs]
        self.assertEqual(len(ids), len(set(ids)), "Duplicate HTML IDs detected")

        # Zero external CDN or remote URLs in HTML, CSS, or JS
        for node in self.nodes:
            for attr in ("src", "href"):
                val = node.attrs.get(attr, "")
                self.assertFalse(
                    val.startswith(("http://", "https://", "//")),
                    f"External resource reference forbidden: <{node.tag} {attr}={val!r}>",
                )
        self.assertNotRegex(self.html, r"https?://")
        self.assertNotRegex(self.css, r"@import\s+|https?://")
        self.assertNotRegex(self.js, r"https?://")

        # Escaped DOM construction only (zero innerHTML / outerHTML / document.write)
        self.assertNotIn("innerHTML", self.js)
        self.assertNotIn("outerHTML", self.js)
        self.assertNotIn("document.write", self.js)
        self.assertIn("textContent", self.js)
        self.assertIn("createElement", self.js)
        self.assertIn(SESSION_TOKEN_HEADER, self.js)
        self.assertIn(SESSION_TOKEN_PLACEHOLDER, self.html)

        # No GAMS code editor textarea
        textareas = [n for n in self.nodes if n.tag == "textarea"]
        self.assertEqual(textareas, [], "Manage runner UI must not include an arbitrary code editor")

    def test_wai_aria_landmarks_modal_controls_and_focus_styles(self) -> None:
        tags = {n.tag for n in self.nodes}
        for required in ("header", "main", "aside", "footer", "h1", "form", "fieldset"):
            self.assertIn(required, tags, f"Missing semantic <{required}> element")

        html_el = next(n for n in self.nodes if n.tag == "html")
        self.assertEqual(html_el.attrs.get("lang"), "en")

        # Skip link target exists
        skip = next(
            (n for n in self.nodes if n.tag == "a" and n.attrs.get("href", "").startswith("#")),
            None,
        )
        self.assertIsNotNone(skip)
        self.assertIn(skip.attrs["href"][1:], self.by_id)

        # Consent modal ARIA attributes
        modal = self.by_id.get("consentModal")
        self.assertIsNotNone(modal)
        self.assertEqual(modal.attrs.get("role"), "dialog")
        self.assertEqual(modal.attrs.get("aria-modal"), "true")
        self.assertIn(modal.attrs.get("aria-labelledby"), self.by_id)
        self.assertIn(modal.attrs.get("aria-describedby"), self.by_id)

        # Progress bar ARIA attributes
        bar = self.by_id.get("liveProgressBar")
        self.assertIsNotNone(bar)
        self.assertEqual(bar.attrs.get("role"), "progressbar")
        self.assertEqual(bar.attrs.get("aria-valuemin"), "0")
        self.assertEqual(bar.attrs.get("aria-valuemax"), "100")

        # Every interactive control has an accessible name
        labels_for = {
            n.attrs["for"]: n.text_content()
            for n in self.nodes
            if n.tag == "label" and n.attrs.get("for")
        }
        for node in self.nodes:
            if node.tag not in ("input", "select", "button"):
                continue
            ctrl_id = node.attrs.get("id", "")
            has_name = (
                bool(ctrl_id and labels_for.get(ctrl_id))
                or bool(node.attrs.get("aria-label", "").strip())
                or (node.tag == "button" and bool(node.text_content()))
            )
            self.assertTrue(has_name, f"Interactive control <{node.tag} id='{ctrl_id}'> missing accessible name")

        # Focus-visible CSS present and no outline: none
        self.assertIn(":focus-visible", self.css)
        self.assertNotRegex(self.css, r"outline\s*:\s*(none|0)\b")

        # Non-endorsement notice present
        self.assertIn("not affiliated with or endorsed by", self.html.lower())

    def test_info_only_caveats_are_not_warnings(self) -> None:
        def badge(*severities: str) -> str:
            caveats = [{"severity": s, "message": "m"} for s in severities]
            return _extract_badge_and_caveats({"ok": True, "caveats": caveats})[0]

        self.assertEqual(badge("info"), "PASS")
        self.assertEqual(badge("info", "warn"), "WARN")
        self.assertEqual(badge("info", "do_not_use"), "WARN")
        self.assertIn('role: urgent ? "alert" : null', self.js)
        self.assertIn('class: urgent ? "alert-banner alert-caveat" : "alert-banner"', self.js)
        self.assertIn('run.alert_count > 0 ? " caveat(s) / alert(s)" : " informational note(s)"', self.js)
        self.assertIn('"pill pill-neutral"', self.js)

    def test_static_assets_served_over_http(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = _make_sample_project(Path(tmp))
            app = ManageWebApp(project, preflight_fn=_ok_preflight)
            with _RunningServer(project, app=app) as srv:
                for path, expected_ct in (
                    ("/static/app.js", "javascript"),
                    ("/static/style.css", "text/css"),
                ):
                    st, hdrs, body = srv.request("GET", path)
                    self.assertEqual(st, 200)
                    self.assertIn(expected_ct, hdrs.get("content-type", ""))
                    self.assertGreater(len(body), 100)


# Runs in the page after app.js: what the user sees and what the page sends
_PAGE_SCRIPT = """
(async () => {
  const el = (id) => document.getElementById(id), seen = {};
  const until = async (done) => { while (!done()) await new Promise((r) => setTimeout(r, 20)); };
  const shown = (id) => el(id).getClientRects().length > 0;
  const change = (id, value, event) => { el(id).value = value; el(id).dispatchEvent(new Event(event, { bubbles: true })); };
  const choose = (name) => {
    const files = new DataTransfer();
    files.items.add(new File(["PK\\x03\\x04"], name));
    el("samFileInput").files = files.files;
    el("samFileInput").dispatchEvent(new Event("change", { bubbles: true }));
  };
  const told = () => until(() => /^This run (will|cannot)/.test(el("runDataText").textContent));
  await until(() => el("countrySelect").options.length > 1 && !el("runBtn").disabled);
  await told();
  seen.start = [shown("customSamPanel"), shown("customCountryCodeWrap"), el("runDataText").textContent];
  change("countrySelect", "__CUSTOM__", "change");
  choose("bad_syn.xlsx");
  change("customCountryInput", "SYN", "input");
  el("runBtn").click();
  await until(() => shown("formErrorBanner"));
  seen.bad = [el("formErrorBanner").textContent, el("samStatusHint").textContent];
  choose("mine.xlsx");
  change("toYearInput", "20x", "input");
  el("runBtn").click();
  await until(() => el("formErrorBanner").textContent.includes("year"));
  change("toYearInput", "2030", "input");
  await told();
  seen.good = [shown("customSamPanel"), shown("customCountryCodeWrap"), el("runDataText").textContent];
  el("runBtn").click();
  await until(() => el("liveSamText").textContent);
  seen.live = el("liveSamText").textContent;
  // the run has its folder a moment after its start
  await until(() => el("pastRunsList").textContent.includes("20261227-101112-SYN-abc123") || el("refreshRunsBtn").click());
  seen.runs = el("pastRunsList").textContent.split("20261227-101112-SYN-abc123").length - 1;
  await fetch("/api/sam/validate", { method: "POST", body: JSON.stringify({ seen }), headers: {
    "Content-Type": "application/json",
    "X-OpenGAMS-Manage-Token": document.querySelector('meta[name="opengams-manage-token"]').content } });
})();
"""


class TestManagePageInBrowser(unittest.TestCase):
    """What the page shows is what it sends."""

    def test_run_uses_the_workbook_on_the_page(self) -> None:
        names = ("chromium", "chromium-browser", "google-chrome", "chrome")
        browser = next(filter(None, map(shutil.which, names)), None)
        if browser is None:
            self.skipTest("no Chromium browser installed")
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        project = _make_sample_project(Path(tmp.name))
        static = Path(tmp.name, "static")
        shutil.copytree(MANAGE_STATIC_DIR, static)
        with open(static / "app.js", "a", encoding="utf-8") as script:
            script.write(_PAGE_SCRIPT)
        used: list[dict[str, Any]] = []
        done = threading.Event()
        self.addCleanup(done.set)

        def run(project_dir: Path, **choices: Any) -> dict[str, Any]:
            used.append(choices)
            run_id = "20261227-101112-SYN-abc123"
            (project_dir / "runs" / run_id).mkdir()
            choices["progress_callback"]({"event": "run_started", "run_id": run_id, "message": "Starting"})
            done.wait(60)
            return {"status": "completed"}

        def check(path: Path) -> dict[str, Any]:
            return {"valid": "bad_syn" not in path.name, "issues": []}

        app = ManageWebApp(project, preflight_fn=_ok_preflight, validate_sam_fn=check, run_project_fn=run)
        info = app.get_project_info()
        app.grant_trust({"confirmed": True, **{k: info[k] for k in ("pinned_commit", "manifest_sha256")}})
        told: queue.Queue[dict[str, Any]] = queue.Queue()
        validate = app.validate_sam

        def validate_or_tell(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            if "seen" not in payload:
                return validate(payload)
            told.put(payload["seen"])
            return 200, {}

        app.validate_sam = validate_or_tell  # type: ignore[method-assign]
        opened = threading.Event()
        first = app.get_initial_state

        def state() -> dict[str, Any]:
            opened.set()
            return first()

        app.get_initial_state = state  # type: ignore[method-assign]
        # Without a desktop, Chrome waits 25 s for each of its services that does not answer before it opens the page.
        env = {**os.environ, "DBUS_SESSION_BUS_ADDRESS": "disabled:", "DBUS_SYSTEM_BUS_ADDRESS": "disabled:"}
        errors = Path(tmp.name, "chrome.txt")
        with mock.patch("opengams.manage.web.STATIC_DIR", static), _RunningServer(project, app=app) as srv, open(
            errors, "wb") as stderr:
            def start(profile: str) -> subprocess.Popen[bytes]:
                return subprocess.Popen(
                    [browser, "--headless=new", "--no-sandbox", "--disable-gpu", f"--user-data-dir={tmp.name}/{profile}",
                     f"http://127.0.0.1:{srv.port}/"], stdout=subprocess.DEVNULL, stderr=stderr, env=env,
                )

            page = start("profile")
            try:
                # The start of the browser is not the page's time. It can crash before it opens the page: one more try.
                if not opened.wait(60):
                    page.kill()
                    page.wait()
                    page = start("profile2")
                if not opened.wait(120):
                    self.fail("the browser did not open the page: " + errors.read_text(errors="replace")[-3000:])
                seen = told.get(timeout=60)  # it comes as soon as the page is through
            except queue.Empty:
                self.fail("the page did not come to its end: " + errors.read_text(errors="replace")[-3000:])
            finally:
                done.set()
                page.terminate()
                page.wait()
        self.assertEqual(seen["start"][:2], [False, False])
        self.assertIn("no SAM of your own", seen["start"][2])
        self.assertIn("no run was started", seen["bad"][0])
        self.assertIn("bad_syn.xlsx cannot be used", seen["bad"][1])
        self.assertEqual(seen["good"][:2], [True, True])
        self.assertRegex(seen["good"][2], r"country SYN, \S*mine\S*\.xlsx")
        self.assertEqual(len(used), 1)
        self.assertIn("mine", Path(used[0]["sam_path"]).name)
        self.assertEqual((used[0]["country"], used[0]["to_year"]), ("SYN", 2030))
        self.assertIn("mine", seen["live"])
        self.assertEqual(seen["runs"], 1, "a running run is listed once")


class TestStartMessage(unittest.TestCase):
    def test_start_message_reaches_a_file_at_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = _make_sample_project(Path(tmp))
            for command in (["studio"], ["manage", "ui", str(project)]):
                with self.subTest(command=command):
                    server = subprocess.Popen(
                        [sys.executable, "-m", "opengams", *command, "--port", "0", "--no-open"], cwd=REPO_ROOT,
                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                    )
                    killer = threading.Timer(30, server.kill)
                    killer.start()
                    try:
                        assert server.stdout is not None
                        self.assertIn("http://127.0.0.1:", server.stdout.readline())
                    finally:
                        killer.cancel()
                        server.kill()
                        server.communicate()


class TestStudioSandboxNotWeakened(unittest.TestCase):
    """Regression guard: ``opengams/studio/server.py`` MUST remain permanently
    sandboxed with ``allow_exec=False`` and ``allow_file_io=False``.
    """

    def test_studio_server_ast_enforces_sandbox_flags(self) -> None:
        source = STUDIO_SERVER_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(STUDIO_SERVER_PATH))

        runtime_calls: list[ast.Call] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                name = func.id if isinstance(func, ast.Name) else (
                    func.attr if isinstance(func, ast.Attribute) else ""
                )
                if name in ("GAMSRuntime", "Runtime"):
                    runtime_calls.append(node)

        self.assertGreaterEqual(
            len(runtime_calls), 3, "Expected Studio server to construct sandboxed runtimes"
        )
        for call in runtime_calls:
            kw_map = {kw.arg: kw.value for kw in call.keywords if kw.arg is not None}
            self.assertIn("allow_exec", kw_map, "Studio GAMSRuntime call must explicitly set allow_exec=False")
            self.assertIn("allow_file_io", kw_map, "Studio GAMSRuntime call must explicitly set allow_file_io=False")
            self.assertIsInstance(kw_map["allow_exec"], ast.Constant)
            self.assertIs(kw_map["allow_exec"].value, False)
            self.assertIsInstance(kw_map["allow_file_io"], ast.Constant)
            self.assertIs(kw_map["allow_file_io"].value, False)

    def test_studio_runtime_blocks_exec_and_file_io(self) -> None:
        st_exec, data_exec = studio_handle_run_request(
            {"source": "Scalar a / 1 /;\nexecute 'echo should_never_run';"}
        )
        self.assertEqual(st_exec, 400)
        self.assertFalse(data_exec["ok"])
        self.assertIn("disabled", data_exec["error"].lower())

        st_io, data_io = studio_handle_run_request(
            {"source": "Set s /\n$include /etc/hosts\n/;"}
        )
        self.assertEqual(st_io, 400)
        self.assertFalse(data_io["ok"])
        self.assertIn("disabled", data_io["error"].lower())


if __name__ == "__main__":
    unittest.main()
