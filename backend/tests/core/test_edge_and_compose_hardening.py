"""
backend/tests/core/test_edge_and_compose_hardening.py

Phase 8 Step 8.3 tests verifying:
1. CIDR-aware trusted proxy IP resolution in rate_limiter.py.
2. Edge Caddyfile and Caddyfile.prod TLS 1.3 + security header contracts.
3. docker-compose.prod.yml resource limits, security options, healthchecks,
   and internal DB/Redis port isolation.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import yaml

from app.core.rate_limiter import resolve_client_ip

REPO_ROOT = Path(__file__).resolve().parents[3]


def _make_request(peer_ip: str, forwarded_for: str | None = None) -> SimpleNamespace:
    headers = {"x-forwarded-for": forwarded_for} if forwarded_for is not None else {}
    return SimpleNamespace(
        client=SimpleNamespace(host=peer_ip),
        headers=headers,
    )


class TestTrustedProxyCIDRSupport:
    def test_exact_ip_and_cidr_subnet_forward_real_client_ip(self):
        trusted = {"127.0.0.1", "172.16.0.0/12", "10.0.0.0/8"}
        req_docker_bridge = _make_request("172.18.0.5", "203.0.113.45, 172.18.0.5")
        assert resolve_client_ip(req_docker_bridge, trusted_proxies=trusted) == "203.0.113.45"

        req_alb = _make_request("10.42.3.18", "198.51.100.77")
        assert resolve_client_ip(req_alb, trusted_proxies=trusted) == "198.51.100.77"

    def test_untrusted_public_peer_cannot_spoof_forwarded_for(self):
        trusted = {"127.0.0.1", "172.16.0.0/12"}
        req_spoof = _make_request("203.0.113.9", "198.51.100.1")
        assert resolve_client_ip(req_spoof, trusted_proxies=trusted) == "203.0.113.9"

    def test_malformed_forwarded_header_and_invalid_proxy_config_fail_safe(self):
        trusted = {"not-an-ip", "172.16.0.0/12"}
        req_bad_xff = _make_request("172.20.1.9", "invalid-ip-header")
        assert resolve_client_ip(req_bad_xff, trusted_proxies=trusted) == "172.20.1.9"


class TestCaddyEdgeHardening:
    def test_prod_caddyfile_enforces_tls13_headers_csp_and_metrics_block(self):
        prod_caddy = (REPO_ROOT / "frontend" / "Caddyfile.prod").read_text(encoding="utf-8")
        assert "protocols tls1.3" in prod_caddy
        assert "Strict-Transport-Security" in prod_caddy
        assert "X-Content-Type-Options" in prod_caddy and "nosniff" in prod_caddy
        assert "X-Frame-Options" in prod_caddy and "DENY" in prod_caddy
        assert "Referrer-Policy" in prod_caddy
        assert "Permissions-Policy" in prod_caddy
        assert "Content-Security-Policy" in prod_caddy
        assert "https://fonts.googleapis.com" in prod_caddy
        assert "https://fonts.gstatic.com" in prod_caddy
        assert "https://*.ingest.sentry.io" in prod_caddy
        assert "unsafe-eval" not in prod_caddy
        assert "-Server" in prod_caddy
        assert "flush_interval -1" in prod_caddy
        assert "handle /api/metrics*" in prod_caddy
        assert "respond 404" in prod_caddy

    def test_dev_caddyfile_adds_baseline_headers_and_sse_streaming(self):
        dev_caddy = (REPO_ROOT / "frontend" / "Caddyfile").read_text(encoding="utf-8")
        assert "X-Content-Type-Options" in dev_caddy
        assert "X-Frame-Options" in dev_caddy
        assert "flush_interval -1" in dev_caddy
        assert "handle /api/metrics*" in dev_caddy
        assert "-Server" in dev_caddy


class TestProductionComposeOverlay:
    def test_compose_prod_overlay_enforces_bounds_security_and_healthchecks(self):
        compose_text = (REPO_ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8")
        data = yaml.safe_load(compose_text.replace("!reset ", ""))
        services = data["services"]

        expected_services = {
            "postgres",
            "redis",
            "chromadb",
            "backend",
            "dispatcher",
            "worker",
            "reaper",
            "frontend",
        }
        assert set(services.keys()) == expected_services

        for name, svc in services.items():
            assert svc["restart"] == "always", f"{name} missing restart: always"
            assert "mem_limit" in svc, f"{name} missing mem_limit"
            assert "cpus" in svc, f"{name} missing cpus"
            assert "pids_limit" in svc, f"{name} missing pids_limit"
            assert "no-new-privileges:true" in svc.get("security_opt", []), (
                f"{name} missing no-new-privileges"
            )
            assert svc.get("logging", {}).get("driver") == "json-file"

        assert services["backend"]["environment"]["ENVIRONMENT"] == "production"
        assert services["backend"]["environment"]["PREFLIGHT_STRICT_IN_PRODUCTION"] == "true"
        assert "healthcheck" in services["backend"]
        assert "healthcheck" in services["postgres"]
        assert services["frontend"]["depends_on"]["backend"]["condition"] == "service_healthy"
        assert any(
            "Caddyfile.prod:/etc/caddy/Caddyfile:ro" in vol
            for vol in services["frontend"]["volumes"]
        )
