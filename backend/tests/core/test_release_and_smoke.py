"""
backend/tests/core/test_release_and_smoke.py

Phase 8 Step 8.6 verification:
1. Validates `.github/workflows/ci.yml` SHA pinning and `release_gates` container/Trivy/IaC steps.
2. Validates `docs/deployment/pilot-launch-checklist.md` completeness.
3. Executes `scripts/prod_smoke_test.py` against an ephemeral local HTTP server for both
   full-pass (edge + API + Bearer metrics + admin auth) and fail-closed degradation scenarios.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
SMOKE_SCRIPT_PATH = REPO_ROOT / "scripts" / "prod_smoke_test.py"
CI_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"
PILOT_CHECKLIST_PATH = REPO_ROOT / "docs" / "deployment" / "pilot-launch-checklist.md"


def _load_smoke_module():
    spec = importlib.util.spec_from_file_location("eduintel_prod_smoke", SMOKE_SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["eduintel_prod_smoke"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_ci_workflow_pins_actions_and_enforces_release_gates():
    ci = yaml.safe_load(CI_WORKFLOW_PATH.read_text(encoding="utf-8"))
    jobs = ci["jobs"]
    assert {"lint", "security", "backend", "frontend", "release_gates"}.issubset(jobs.keys())

    # Every external action reference must remain commit-SHA pinned
    sha_pattern = re.compile(r"@[0-9a-f]{40}$")
    for job_name, job in jobs.items():
        for step in job.get("steps", []):
            uses = step.get("uses")
            if uses:
                assert sha_pattern.search(uses), f"Unpinned action in {job_name}: {uses}"

    rg_steps = "\n".join(str(step.get("run", "")) for step in jobs["release_gates"]["steps"])
    assert "eduintel-backend:ci" in rg_steps
    assert "eduintel-frontend:ci" in rg_steps
    assert "10001" in rg_steps
    assert "rg.HAVE_RE2 is True" in rg_steps
    assert "Caddyfile.prod" in rg_steps
    assert "aquasec/trivy:0.58.1" in rg_steps
    assert "--severity CRITICAL --exit-code 1" in rg_steps
    assert "docker-compose.prod.yml config --quiet" in rg_steps
    assert "amtool" in rg_steps
    assert "promtool" in rg_steps
    assert "hashicorp/terraform:1.9" in rg_steps

    lint_steps = "\n".join(str(step.get("run", "")) for step in jobs["lint"]["steps"])
    assert "prod_smoke_test.py" in lint_steps


def test_pilot_launch_checklist_references_authoritative_gates():
    doc = PILOT_CHECKLIST_PATH.read_text(encoding="utf-8")
    for required in (
        "app.core.preflight",
        "create_platform_admin.py",
        "prod_smoke_test.py",
        "verify_migrations.sh",
        "backup.sh",
        "EduIntelBackendDown",
        "restore-db-instance-to-point-in-time",
        "f6a7b8c9d0e1",
    ):
        assert required in doc


def _start_mock_server(state: dict) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002, ARG002
            return

        def send_header(self, keyword, value):
            if keyword.lower() == "server" and state.get("strip_server", True):
                return
            super().send_header(keyword, value)

        def _send_json(self, code: int, payload: object, extra_headers: dict[str, str] | None = None):
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            if self.path == "/":
                body = b"<!doctype html><html><body>EduIntel</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                if state.get("edge_headers", True):
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("X-Frame-Options", "DENY")
                    self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/api/health":
                self._send_json(200, {"status": "ok", "maintenance": False})
            elif self.path == "/api/health/redis":
                code = 200 if state.get("redis_ok", True) else 503
                self._send_json(code, {"reachable": state.get("redis_ok", True), "latency_ms": 0.4})
            elif self.path.startswith("/api/health/workers"):
                self._send_json(200, {"status": "healthy", "queue_depth": 0})
            elif self.path == "/api/metrics":
                self._send_json(200 if state.get("expose_edge_metrics", False) else 404, {"detail": "Not found"})
            elif self.path == "/internal-metrics":
                auth = self.headers.get("Authorization", "")
                if auth == "Bearer secret-scrape-token" or state.get("allow_unauth_metrics", False):
                    body = b"eduintel_http_requests_total 1\n"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self._send_json(401, {"detail": "Unauthorized"})
            elif self.path == "/api/users/me":
                self._send_json(200, {"email": "ops@eduintelai.in", "is_platform_admin": True})
            elif self.path == "/api/institutions":
                self._send_json(200, [{"slug": "pilot-school"}])
            else:
                self._send_json(404, {"detail": "Unknown"})

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length) if length else b""
            if self.path == "/api/auth/signup":
                self._send_json(403, {"detail": "Public registration is disabled."})
            elif self.path == "/api/auth/login":
                self._send_json(200, {"access_token": "jwt-demo-token", "token_type": "bearer"})
            else:
                self._send_json(404, {"detail": "Unknown"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


def test_prod_smoke_suite_passes_against_healthy_server():
    smoke = _load_smoke_module()
    server, url = _start_mock_server({})
    try:
        passed, results = smoke.run_smoke_suite(
            base_url=url,
            api_prefix="/api",
            expect_edge_headers=True,
            require_daemons=True,
            metrics_url=f"{url}/internal-metrics",
            metrics_token="secret-scrape-token",
            admin_email="ops@eduintelai.in",
            admin_password="ValidPassword123!",
        )
    finally:
        server.shutdown()
        server.server_close()

    assert passed is True, results
    names = {r.name for r in results}
    assert {
        "backend_health",
        "redis_health",
        "workers_health",
        "auth_signup_fail_closed",
        "edge_spa_security_headers",
        "edge_metrics_blocked",
        "metrics_unauth_rejected",
        "metrics_bearer_scrape",
        "auth_login_readonly",
        "users_me_profile",
        "platform_admin_institutions_list",
    }.issubset(names)


def test_prod_smoke_suite_fails_closed_on_degraded_or_exposed_edge():
    smoke = _load_smoke_module()
    server, url = _start_mock_server(
        {
            "redis_ok": False,
            "edge_headers": False,
            "expose_edge_metrics": True,
            "allow_unauth_metrics": True,
        }
    )
    try:
        passed, results = smoke.run_smoke_suite(
            base_url=url,
            api_prefix="/api",
            expect_edge_headers=True,
            metrics_url=f"{url}/internal-metrics",
            metrics_token="secret-scrape-token",
        )
    finally:
        server.shutdown()
        server.server_close()

    assert passed is False
    by_name = {r.name: r for r in results}
    assert by_name["redis_health"].passed is False
    assert by_name["edge_spa_security_headers"].passed is False
    assert by_name["edge_metrics_blocked"].passed is False
    assert by_name["metrics_unauth_rejected"].passed is False
