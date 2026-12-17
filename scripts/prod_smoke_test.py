#!/usr/bin/env python3
"""
scripts/prod_smoke_test.py

Zero-mutation Production Smoke & Readiness Probe (Phase 8 Step 8.6).
Uses Python standard library HTTP/cookie primitives so it executes cleanly
from any operator host, CI runner, or bastion without virtualenv dependencies.

Checks performed:
  1. Health endpoint (`{api}/health`) -> HTTP 200, status == "ok", maintenance == False.
  2. Redis readiness (`{api}/health/redis`) -> HTTP 200, reachable == True.
  3. Worker readiness (`{api}/health/workers[?require_daemons=true]`) -> HTTP 200.
  4. Public signup fail-closed guard (`POST {api}/auth/signup`) -> HTTP 403.
  5. Optional Caddy Edge checks (`--expect-edge-headers`):
     - `GET /` -> HTTP 200 HTML with `nosniff`, `DENY`, `Referrer-Policy`, absent `Server`.
     - `GET /api/metrics` -> HTTP 404 (never publicly exposed).
  6. Optional direct Prometheus `/metrics` check (`--metrics-url` + `--metrics-token`):
     - Unauthenticated scrape fails closed (HTTP 401/403).
     - Authenticated Bearer scrape returns HTTP 200 with `eduintel_` metrics.
  7. Optional read-only authenticated Platform Admin check (`--admin-email` / `--admin-password`):
     - `POST {api}/auth/login` -> HTTP 200 + `access_token` / session cookie.
     - `GET {api}/users/me` -> HTTP 200 matching user email.
     - `GET {api}/institutions` -> HTTP 200 when `is_platform_admin` is True.
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import ssl
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class SmokeCheckResult:
    name: str
    passed: bool
    status_code: int | None
    duration_ms: float
    detail: str


class HttpResponseData:
    """Lightweight uniform response container for standard and error HTTP responses."""

    def __init__(self, status_code: int, headers: dict[str, str], body: bytes) -> None:
        self.status_code = status_code
        self.headers = {k.lower(): v for k, v in headers.items()}
        self.body = body

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


def build_opener(insecure: bool = False) -> urllib.request.OpenerDirector:
    cookie_jar = http.cookiejar.CookieJar()
    handlers: list[urllib.request.BaseHandler] = [urllib.request.HTTPCookieProcessor(cookie_jar)]
    if insecure:
        ctx = ssl._create_unverified_context()  # nosec B323 -- explicit --insecure CLI flag for local self-signed probes only
        handlers.append(urllib.request.HTTPSHandler(context=ctx))
    return urllib.request.build_opener(*handlers)


def http_request(
    opener: urllib.request.OpenerDirector,
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout: float = 10.0,
) -> HttpResponseData:
    if not url.startswith(("http://", "https://")):
        raise ValueError(f"Unsupported URL scheme in smoke probe: {url}")

    data = json.dumps(json_body).encode("utf-8") if json_body is not None else None
    req_headers = dict(headers or {})
    if json_body is not None:
        req_headers.setdefault("Content-Type", "application/json")

    req = urllib.request.Request(url=url, data=data, headers=req_headers, method=method.upper())  # noqa: S310
    try:
        with opener.open(req, timeout=timeout) as resp:  # noqa: S310
            return HttpResponseData(resp.status, dict(resp.headers.items()), resp.read())
    except urllib.error.HTTPError as exc:
        body = exc.read() if exc.fp is not None else b""
        return HttpResponseData(exc.code, dict(exc.headers.items()), body)


def join_url(base_url: str, api_prefix: str, path: str) -> str:
    clean_base = base_url.rstrip("/")
    clean_prefix = f"/{api_prefix.strip('/')}" if api_prefix.strip("/") else ""
    clean_path = f"/{path.lstrip('/')}"
    return f"{clean_base}{clean_prefix}{clean_path}"


def _run_timed(name: str, fn) -> SmokeCheckResult:
    started = time.perf_counter()
    try:
        status_code, passed, detail = fn()
    except Exception as exc:  # noqa: BLE001
        elapsed = (time.perf_counter() - started) * 1000.0
        return SmokeCheckResult(
            name=name,
            passed=False,
            status_code=None,
            duration_ms=round(elapsed, 2),
            detail=f"{type(exc).__name__}: {exc}",
        )
    elapsed = (time.perf_counter() - started) * 1000.0
    return SmokeCheckResult(
        name=name,
        passed=passed,
        status_code=status_code,
        duration_ms=round(elapsed, 2),
        detail=detail,
    )


def run_smoke_suite(
    *,
    base_url: str,
    api_prefix: str = "",
    expect_edge_headers: bool = False,
    require_daemons: bool = False,
    metrics_url: str | None = None,
    metrics_token: str | None = None,
    admin_email: str | None = None,
    admin_password: str | None = None,
    timeout: float = 10.0,
    insecure: bool = False,
) -> tuple[bool, list[SmokeCheckResult]]:
    opener = build_opener(insecure=insecure)
    results: list[SmokeCheckResult] = []

    def check_health():
        url = join_url(base_url, api_prefix, "/health")
        resp = http_request(opener, "GET", url, timeout=timeout)
        payload = resp.json() if resp.status_code == 200 else {}
        ok = resp.status_code == 200 and payload.get("status") == "ok" and payload.get("maintenance") is False
        return resp.status_code, ok, f"status={payload.get('status')} maintenance={payload.get('maintenance')}"

    def check_redis():
        url = join_url(base_url, api_prefix, "/health/redis")
        resp = http_request(opener, "GET", url, timeout=timeout)
        payload = resp.json() if resp.body else {}
        ok = resp.status_code == 200 and payload.get("reachable") is True
        return resp.status_code, ok, f"reachable={payload.get('reachable')} latency_ms={payload.get('latency_ms')}"

    def check_workers():
        suffix = "?require_daemons=true" if require_daemons else ""
        url = join_url(base_url, api_prefix, f"/health/workers{suffix}")
        resp = http_request(opener, "GET", url, timeout=timeout)
        payload = resp.json() if resp.body else {}
        ok = resp.status_code == 200
        return resp.status_code, ok, f"status={payload.get('status')} queue_depth={payload.get('queue_depth')}"

    def check_signup_disabled():
        url = join_url(base_url, api_prefix, "/auth/signup")
        resp = http_request(opener, "POST", url, json_body={}, timeout=timeout)
        ok = resp.status_code == 403
        return resp.status_code, ok, "public signup fail-closed (403)" if ok else "unexpected signup response"

    results.extend(
        [
            _run_timed("backend_health", check_health),
            _run_timed("redis_health", check_redis),
            _run_timed("workers_health", check_workers),
            _run_timed("auth_signup_fail_closed", check_signup_disabled),
        ]
    )

    if expect_edge_headers:
        def check_edge_spa():
            url = f"{base_url.rstrip('/')}/"
            resp = http_request(opener, "GET", url, timeout=timeout)
            missing: list[str] = []
            if resp.headers.get("x-content-type-options") != "nosniff":
                missing.append("X-Content-Type-Options!=nosniff")
            if resp.headers.get("x-frame-options") != "DENY":
                missing.append("X-Frame-Options!=DENY")
            if not resp.headers.get("referrer-policy"):
                missing.append("Referrer-Policy missing")
            if "server" in resp.headers:
                missing.append(f"Server header exposed ({resp.headers['server']})")
            html_ok = "<html" in resp.text().lower() or "<!doctype html" in resp.text().lower()
            ok = resp.status_code == 200 and html_ok and not missing
            detail = "edge HTML + headers verified" if ok else f"issues={missing} html_ok={html_ok}"
            return resp.status_code, ok, detail

        def check_edge_metrics_blocked():
            url = join_url(base_url, api_prefix or "/api", "/metrics")
            resp = http_request(opener, "GET", url, timeout=timeout)
            ok = resp.status_code == 404
            return resp.status_code, ok, "public /api/metrics blocked (404)" if ok else "metrics endpoint exposed at edge"

        results.extend(
            [
                _run_timed("edge_spa_security_headers", check_edge_spa),
                _run_timed("edge_metrics_blocked", check_edge_metrics_blocked),
            ]
        )

    if metrics_url:
        if metrics_token:
            def check_metrics_unauth():
                resp = http_request(opener, "GET", metrics_url, timeout=timeout)
                ok = resp.status_code in (401, 403, 404)
                return resp.status_code, ok, "unauthenticated metrics scrape rejected"

            def check_metrics_bearer():
                resp = http_request(
                    opener,
                    "GET",
                    metrics_url,
                    headers={"Authorization": f"Bearer {metrics_token}"},
                    timeout=timeout,
                )
                body = resp.text()
                ok = resp.status_code == 200 and "eduintel_" in body
                return resp.status_code, ok, "authenticated Prometheus scrape OK" if ok else "missing eduintel_ metrics"

            results.extend(
                [
                    _run_timed("metrics_unauth_rejected", check_metrics_unauth),
                    _run_timed("metrics_bearer_scrape", check_metrics_bearer),
                ]
            )
        else:
            def check_metrics_open():
                resp = http_request(opener, "GET", metrics_url, timeout=timeout)
                ok = resp.status_code == 200 and "eduintel_" in resp.text()
                return resp.status_code, ok, "metrics endpoint readable"

            results.append(_run_timed("metrics_scrape", check_metrics_open))

    if admin_email and admin_password:
        auth_state: dict[str, Any] = {}

        def check_login():
            url = join_url(base_url, api_prefix, "/auth/login")
            resp = http_request(
                opener,
                "POST",
                url,
                json_body={"email": admin_email, "password": admin_password},
                timeout=timeout,
            )
            payload = resp.json() if resp.status_code == 200 else {}
            token = payload.get("access_token")
            auth_state["token"] = token
            ok = resp.status_code == 200 and bool(token)
            return resp.status_code, ok, "admin login succeeded" if ok else "admin login failed"

        results.append(_run_timed("auth_login_readonly", check_login))

        if auth_state.get("token"):
            def check_users_me():
                url = join_url(base_url, api_prefix, "/users/me")
                resp = http_request(
                    opener,
                    "GET",
                    url,
                    headers={"Authorization": f"Bearer {auth_state['token']}"},
                    timeout=timeout,
                )
                payload = resp.json() if resp.status_code == 200 else {}
                auth_state["is_platform_admin"] = bool(payload.get("is_platform_admin"))
                ok = resp.status_code == 200 and str(payload.get("email", "")).lower() == admin_email.strip().lower()
                return resp.status_code, ok, f"email={payload.get('email')} platform_admin={auth_state['is_platform_admin']}"

            results.append(_run_timed("users_me_profile", check_users_me))

            if auth_state.get("is_platform_admin"):
                def check_institutions_list():
                    url = join_url(base_url, api_prefix, "/institutions")
                    resp = http_request(
                        opener,
                        "GET",
                        url,
                        headers={"Authorization": f"Bearer {auth_state['token']}"},
                        timeout=timeout,
                    )
                    payload = resp.json() if resp.status_code == 200 else []
                    ok = resp.status_code == 200 and isinstance(payload, list)
                    return resp.status_code, ok, f"institutions_count={len(payload) if isinstance(payload, list) else -1}"

                results.append(_run_timed("platform_admin_institutions_list", check_institutions_list))

    all_passed = all(r.passed for r in results)
    return all_passed, results


def main() -> int:
    parser = argparse.ArgumentParser(description="EduIntel Production Smoke Suite (Step 8.6)")
    parser.add_argument("--base-url", required=True, help="Target origin (e.g. http://127.0.0.1:8000 or https://eduintelai.in)")
    parser.add_argument("--api-prefix", default="", help="API path prefix (e.g. /api behind Caddy; empty for direct backend)")
    parser.add_argument("--expect-edge-headers", action="store_true", help="Assert SPA HTML, edge security headers, and 404 on /api/metrics")
    parser.add_argument("--require-daemons", action="store_true", help="Require live dispatcher/worker/reaper Redis heartbeats")
    parser.add_argument("--metrics-url", default=None, help="Optional direct internal /metrics URL")
    parser.add_argument("--metrics-token", default=None, help="Optional PROMETHEUS_METRICS_TOKEN for Bearer scrape check")
    parser.add_argument("--admin-email", default=None, help="Optional read-only login check email")
    parser.add_argument("--admin-password", default=None, help="Optional read-only login check password")
    parser.add_argument("--timeout", type=float, default=10.0, help="Per-request timeout in seconds")
    parser.add_argument("--insecure", action="store_true", help="Skip TLS verification (local self-signed testing only)")
    parser.add_argument("--json-output", default=None, help="Optional JSON report path")
    args = parser.parse_args()

    all_passed, results = run_smoke_suite(
        base_url=args.base_url,
        api_prefix=args.api_prefix,
        expect_edge_headers=args.expect_edge_headers,
        require_daemons=args.require_daemons,
        metrics_url=args.metrics_url,
        metrics_token=args.metrics_token,
        admin_email=args.admin_email,
        admin_password=args.admin_password,
        timeout=args.timeout,
        insecure=args.insecure,
    )

    report = {
        "base_url": args.base_url,
        "all_passed": all_passed,
        "checks": [asdict(r) for r in results],
    }

    for r in results:
        tag = "PASS" if r.passed else "FAIL"
        print(f"[{tag}] {r.name:<34} status={r.status_code} ({r.duration_ms:.2f}ms) :: {r.detail}")

    if args.json_output:
        with open(args.json_output, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)

    return 0 if all_passed else 1


if __name__ == "__main__":
    sys.exit(main())
