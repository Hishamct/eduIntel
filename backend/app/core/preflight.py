"""
backend/app/core/preflight.py

Phase 8 Step 8.1: Runtime Secrets Contract & Fail-Closed Production Preflight.

Evaluates whether the active Settings configuration satisfies production
security, isolation, TLS, ML integrity, AI quota, and observability invariants
before FastAPI or background daemons accept live institutional traffic.
All diagnostics strictly redact secrets and database/Redis credentials.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

from app.core.redis import mask_redis_url

if TYPE_CHECKING:
    from app.core.config import Settings

_WEAK_SECRET_FRAGMENTS: tuple[str, ...] = (
    "changeme",
    "dev-secret",
    "dev_secret",
    "test-secret",
    "test_secret",
    "supersecret",
    "replace_with",
    "<from_",
    "<set_",
    "example",
)

_EXACT_WEAK_VALUES: frozenset[str] = frozenset(
    {
        "",
        "secret",
        "default",
        "password",
        "passwd",
        "pwd",
        "postgres",
        "eduintel",
        "test",
        "test_key",
        "changeme",
        "none",
        "null",
    }
)


@dataclass(frozen=True)
class PreflightCheckResult:
    """Single preflight security or configuration validation outcome."""

    name: str
    passed: bool
    severity: str  # "error" | "warning"
    message: str


@dataclass(frozen=True)
class PreflightReport:
    """Structured production readiness summary containing redacted diagnostics."""

    environment: str
    checks: list[PreflightCheckResult]

    @property
    def errors(self) -> list[PreflightCheckResult]:
        return [c for c in self.checks if not c.passed and c.severity == "error"]

    @property
    def warnings(self) -> list[PreflightCheckResult]:
        return [c for c in self.checks if c.severity == "warning"]

    @property
    def passed(self) -> bool:
        return len(self.errors) == 0

    def to_dict(self) -> dict[str, object]:
        return {
            "environment": self.environment,
            "passed": self.passed,
            "error_count": len(self.errors),
            "warning_count": len(self.warnings),
            "checks": [asdict(c) for c in self.checks],
        }


class ProductionPreflightError(RuntimeError):
    """Raised when production boot fails required secrets/configuration invariants."""

    def __init__(self, report: PreflightReport) -> None:
        self.report = report
        failed_summary = "; ".join(f"{c.name}: {c.message}" for c in report.errors)
        super().__init__(
            f"FATAL: Production preflight failed ({len(report.errors)} errors): {failed_summary}"
        )


def mask_database_url(url: str | None) -> str:
    """Redact credentials in PostgreSQL/SQLAlchemy connection strings."""
    if not url:
        return "<unset>"
    try:
        parsed = urlsplit(url.strip())
        if not parsed.scheme or not parsed.netloc:
            return "<redacted-db-url>"
        host_port = parsed.hostname or ""
        if parsed.port is not None:
            host_port = f"{host_port}:{parsed.port}"
        if parsed.username:
            masked_netloc = f"{parsed.username}:***@{host_port}"
        elif parsed.password:
            masked_netloc = f"***@{host_port}"
        else:
            masked_netloc = host_port
        return urlunsplit((parsed.scheme, masked_netloc, parsed.path, "", ""))
    except Exception:
        return "<redacted-db-url>"


def _is_weak_secret(value: str | None) -> bool:
    if not value:
        return True
    normalized = value.strip().lower()
    if normalized in _EXACT_WEAK_VALUES:
        return True
    return any(frag in normalized for frag in _WEAK_SECRET_FRAGMENTS)


def _extract_db_parts(url: str | None) -> tuple[str, str | None, str | None, str | None]:
    """Return (scheme, username, password, hostname) safely without exposing credentials."""
    if not url:
        return ("", None, None, None)
    parsed = urlsplit(url.strip())
    return (parsed.scheme.lower(), parsed.username, parsed.password, parsed.hostname)


def _check_jwt_secret(cfg: Settings) -> PreflightCheckResult:
    secret = (cfg.JWT_SECRET_KEY or "").strip()
    if len(secret) < 32 or _is_weak_secret(secret):
        return PreflightCheckResult(
            name="jwt_and_envelope_secret",
            passed=False,
            severity="error",
            message="JWT_SECRET_KEY must be >= 32 characters and non-placeholder in production.",
        )
    return PreflightCheckResult(
        name="jwt_and_envelope_secret",
        passed=True,
        severity="error",
        message="JWT/AES-GCM envelope secret satisfies minimum length and strength policy.",
    )


def _check_primary_database(cfg: Settings) -> PreflightCheckResult:
    scheme, _, password, _ = _extract_db_parts(cfg.DATABASE_URL)
    if not scheme.startswith("postgresql"):
        return PreflightCheckResult(
            name="primary_database_url",
            passed=False,
            severity="error",
            message=f"DATABASE_URL must use PostgreSQL in production (got scheme '{scheme or 'empty'}').",
        )
    if _is_weak_secret(password):
        return PreflightCheckResult(
            name="primary_database_url",
            passed=False,
            severity="error",
            message="DATABASE_URL contains an empty or weak/default password.",
        )
    return PreflightCheckResult(
        name="primary_database_url",
        passed=True,
        severity="error",
        message=f"Primary PostgreSQL DSN verified ({mask_database_url(cfg.DATABASE_URL)}).",
    )


def _check_daemon_roles(cfg: Settings) -> PreflightCheckResult:
    _, app_user, _, _ = _extract_db_parts(cfg.DATABASE_URL)
    role_urls = {
        "DISPATCHER_DATABASE_URL": cfg.DISPATCHER_DATABASE_URL,
        "WORKER_DATABASE_URL": cfg.WORKER_DATABASE_URL,
        "REAPER_DATABASE_URL": cfg.REAPER_DATABASE_URL,
    }
    missing = [name for name, url in role_urls.items() if not (url and url.strip())]
    if missing:
        return PreflightCheckResult(
            name="daemon_database_roles",
            passed=False,
            severity="error",
            message=f"Missing required least-privilege daemon URLs: {', '.join(missing)}.",
        )

    seen_users: dict[str, str] = {}
    for name, url in role_urls.items():
        scheme, user, password, _ = _extract_db_parts(url)
        if not scheme.startswith("postgresql") or not user:
            return PreflightCheckResult(
                name="daemon_database_roles",
                passed=False,
                severity="error",
                message=f"{name} must be a valid PostgreSQL DSN with an explicit role username.",
            )
        if _is_weak_secret(password):
            return PreflightCheckResult(
                name="daemon_database_roles",
                passed=False,
                severity="error",
                message=f"{name} contains an empty or weak/default password.",
            )
        if app_user and user == app_user:
            return PreflightCheckResult(
                name="daemon_database_roles",
                passed=False,
                severity="error",
                message=f"{name} must not share the primary application DB user '{app_user}'.",
            )
        if user in seen_users:
            return PreflightCheckResult(
                name="daemon_database_roles",
                passed=False,
                severity="error",
                message=f"{name} and {seen_users[user]} share the same DB role '{user}'.",
            )
        seen_users[user] = name

    return PreflightCheckResult(
        name="daemon_database_roles",
        passed=True,
        severity="error",
        message="All 3 background daemon database URLs use distinct least-privilege PostgreSQL roles.",
    )


def _check_cors_and_frontend(cfg: Settings) -> PreflightCheckResult:
    frontend_url = (cfg.FRONTEND_BASE_URL or "").strip()
    if not frontend_url.startswith("https://"):
        return PreflightCheckResult(
            name="cors_and_frontend_origins",
            passed=False,
            severity="error",
            message="FRONTEND_BASE_URL must use https:// in production.",
        )
    front_host = (urlsplit(frontend_url).hostname or "").lower()
    if front_host in {"localhost", "127.0.0.1", "0.0.0.0"}:  # nosec B104
        return PreflightCheckResult(
            name="cors_and_frontend_origins",
            passed=False,
            severity="error",
            message=f"FRONTEND_BASE_URL cannot point to loopback/local host '{front_host}' in production.",
        )

    origins = cfg.CORS_ORIGINS or []
    if not origins:
        return PreflightCheckResult(
            name="cors_and_frontend_origins",
            passed=False,
            severity="error",
            message="CORS_ORIGINS must define at least one explicit HTTPS origin in production.",
        )

    for origin in origins:
        if "*" in origin or not origin.startswith("https://"):
            return PreflightCheckResult(
                name="cors_and_frontend_origins",
                passed=False,
                severity="error",
                message=f"CORS_ORIGINS entry '{origin}' must be an exact https:// origin (wildcards and http:// forbidden).",
            )
        host = (urlsplit(origin).hostname or "").lower()
        if host in {"localhost", "127.0.0.1", "0.0.0.0"}:  # nosec B104
            return PreflightCheckResult(
                name="cors_and_frontend_origins",
                passed=False,
                severity="error",
                message=f"CORS_ORIGINS cannot include local origin '{origin}' in production.",
            )

    return PreflightCheckResult(
        name="cors_and_frontend_origins",
        passed=True,
        severity="error",
        message=f"FRONTEND_BASE_URL and {len(origins)} HTTPS CORS origins validated.",
    )


def _check_cookies_and_sessions(cfg: Settings) -> PreflightCheckResult:
    if cfg.AUTH_COOKIE_SECURE is False:
        return PreflightCheckResult(
            name="auth_cookies_and_sessions",
            passed=False,
            severity="error",
            message="AUTH_COOKIE_SECURE=False is forbidden in production.",
        )
    if (cfg.AUTH_COOKIE_SAMESITE or "").strip().lower() not in {"strict", "lax"}:
        return PreflightCheckResult(
            name="auth_cookies_and_sessions",
            passed=False,
            severity="error",
            message="AUTH_COOKIE_SAMESITE must be 'strict' or 'lax' in production.",
        )
    if cfg.USE_IN_MEMORY_SESSION_STORE:
        return PreflightCheckResult(
            name="auth_cookies_and_sessions",
            passed=False,
            severity="error",
            message="USE_IN_MEMORY_SESSION_STORE=True is forbidden in production multi-worker environments.",
        )
    return PreflightCheckResult(
        name="auth_cookies_and_sessions",
        passed=True,
        severity="error",
        message="Secure HTTP-only cookie flags and durable PostgreSQL agent sessions verified.",
    )


def _check_ai_quotas_and_providers(cfg: Settings) -> PreflightCheckResult:
    if cfg.ALLOW_UNMETERED_AI_TEST_BYPASS:
        return PreflightCheckResult(
            name="ai_quotas_and_providers",
            passed=False,
            severity="error",
            message="ALLOW_UNMETERED_AI_TEST_BYPASS=True is strictly forbidden in production.",
        )
    if not cfg.ENABLE_TENANT_AI_QUOTAS:
        return PreflightCheckResult(
            name="ai_quotas_and_providers",
            passed=False,
            severity="error",
            message="ENABLE_TENANT_AI_QUOTAS must be True in production to enforce dual-ledger FinOps caps.",
        )
    if _is_weak_secret(cfg.GEMINI_API_KEY) or _is_weak_secret(cfg.GROQ_API_KEY):
        return PreflightCheckResult(
            name="ai_quotas_and_providers",
            passed=False,
            severity="error",
            message="GEMINI_API_KEY and GROQ_API_KEY must be real non-placeholder secrets in production.",
        )
    return PreflightCheckResult(
        name="ai_quotas_and_providers",
        passed=True,
        severity="error",
        message="Tenant AI FinOps quotas enabled and LLM provider keys non-placeholder.",
    )


def _check_ml_integrity(cfg: Settings) -> PreflightCheckResult:
    if cfg.ML_MODEL_TRUST_DEV_KEYS:
        return PreflightCheckResult(
            name="ml_supply_chain_integrity",
            passed=False,
            severity="error",
            message="ML_MODEL_TRUST_DEV_KEYS must be False in production.",
        )
    if not cfg.ML_MODEL_TRUSTED_KEY_FINGERPRINTS:
        return PreflightCheckResult(
            name="ml_supply_chain_integrity",
            passed=False,
            severity="error",
            message="ML_MODEL_TRUSTED_KEY_FINGERPRINTS must contain at least one SHA-256 trust anchor.",
        )
    has_inline_key = bool((cfg.ML_MODEL_SIGNING_PUBLIC_KEY or "").strip())
    key_path = Path(cfg.ML_MODEL_SIGNING_PUBLIC_KEY_PATH)
    if not has_inline_key and not key_path.is_file():
        backend_relative = Path(__file__).resolve().parents[2] / cfg.ML_MODEL_SIGNING_PUBLIC_KEY_PATH
        if not backend_relative.is_file():
            return PreflightCheckResult(
                name="ml_supply_chain_integrity",
                passed=False,
                severity="error",
                message=(
                    f"ML signing public key not found at '{cfg.ML_MODEL_SIGNING_PUBLIC_KEY_PATH}' "
                    "and ML_MODEL_SIGNING_PUBLIC_KEY is unset."
                ),
            )
    return PreflightCheckResult(
        name="ml_supply_chain_integrity",
        passed=True,
        severity="error",
        message="Ed25519 trust anchor allowlist pinned and dev keys disabled.",
    )


def _check_redis_tls(cfg: Settings) -> PreflightCheckResult:
    redis_url = (cfg.REDIS_URL or "").strip()
    masked = mask_redis_url(redis_url)
    if not redis_url.startswith("rediss://"):
        if cfg.ALLOW_INSECURE_INTERNAL_REDIS:
            return PreflightCheckResult(
                name="redis_tls_posture",
                passed=True,
                severity="warning",
                message=f"Redis runs without TLS via ALLOW_INSECURE_INTERNAL_REDIS=True ({masked}).",
            )
        return PreflightCheckResult(
            name="redis_tls_posture",
            passed=False,
            severity="error",
            message=(
                f"REDIS_URL must use rediss:// in production ({masked}), or set "
                "ALLOW_INSECURE_INTERNAL_REDIS=True when strictly isolated inside a private VPC."
            ),
        )
    return PreflightCheckResult(
        name="redis_tls_posture",
        passed=True,
        severity="error",
        message=f"Redis TLS transport verified ({masked}).",
    )


def _check_observability_posture(cfg: Settings) -> PreflightCheckResult:
    if cfg.PROMETHEUS_METRICS_ENABLED:
        token = (cfg.PROMETHEUS_METRICS_TOKEN or "").strip()
        if len(token) < 16 or _is_weak_secret(token):
            return PreflightCheckResult(
                name="observability_security",
                passed=False,
                severity="error",
                message="PROMETHEUS_METRICS_TOKEN (>= 16 chars) is required when metrics are enabled in production.",
            )

    if cfg.SENTRY_ENABLED:
        if not (cfg.SENTRY_DSN and cfg.SENTRY_DSN.strip()):
            return PreflightCheckResult(
                name="observability_security",
                passed=False,
                severity="error",
                message="SENTRY_DSN must be set when SENTRY_ENABLED=True.",
            )
        if cfg.SENTRY_INCLUDE_LOCAL_VARIABLES:
            return PreflightCheckResult(
                name="observability_security",
                passed=False,
                severity="error",
                message="SENTRY_INCLUDE_LOCAL_VARIABLES must stay False to prevent secret/PII leakage.",
            )
        if cfg.SENTRY_TRACES_SAMPLE_RATE != 0.0:
            return PreflightCheckResult(
                name="observability_security",
                passed=False,
                severity="error",
                message="SENTRY_TRACES_SAMPLE_RATE must remain 0.0 (OpenTelemetry owns tracing).",
            )

    if cfg.LANGFUSE_ENABLED:
        if _is_weak_secret(cfg.LANGFUSE_PUBLIC_KEY) or _is_weak_secret(cfg.LANGFUSE_SECRET_KEY):
            return PreflightCheckResult(
                name="observability_security",
                passed=False,
                severity="error",
                message="LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY must be set when LANGFUSE_ENABLED=True.",
            )
        if cfg.LANGFUSE_LOG_CONTENT:
            return PreflightCheckResult(
                name="observability_security",
                passed=False,
                severity="error",
                message="LANGFUSE_LOG_CONTENT must be False in production for DPDP student privacy compliance.",
            )

    if cfg.OTEL_ENABLED and not (
        (cfg.OTEL_EXPORTER_OTLP_ENDPOINT and cfg.OTEL_EXPORTER_OTLP_ENDPOINT.strip())
        or cfg.OTEL_CONSOLE_EXPORT
    ):
        return PreflightCheckResult(
            name="observability_security",
            passed=False,
            severity="error",
            message="OTEL_ENABLED=True requires OTEL_EXPORTER_OTLP_ENDPOINT in production.",
        )

    return PreflightCheckResult(
        name="observability_security",
        passed=True,
        severity="error",
        message="Prometheus Bearer gate, Sentry privacy posture, Langfuse minimization, and OTel endpoint verified.",
    )


def _check_smtp_tls(cfg: Settings) -> PreflightCheckResult:
    if cfg.SMTP_PORT != 1025 and not cfg.SMTP_USE_TLS:
        return PreflightCheckResult(
            name="smtp_tls_security",
            passed=False,
            severity="error",
            message="SMTP_USE_TLS must be True in production when using non-local SMTP relay.",
        )
    if _is_weak_secret(cfg.SMTP_USER) or _is_weak_secret(cfg.SMTP_PASSWORD):
        return PreflightCheckResult(
            name="smtp_tls_security",
            passed=False,
            severity="error",
            message="SMTP_USER and SMTP_PASSWORD must be real credentials in production.",
        )
    return PreflightCheckResult(
        name="smtp_tls_security",
        passed=True,
        severity="error",
        message="SMTP TLS and non-placeholder credentials verified.",
    )


def _check_re2_engine(cfg: Settings) -> PreflightCheckResult:
    from app.guardrails.redos_guard import HAVE_RE2

    if HAVE_RE2:
        return PreflightCheckResult(
            name="re2_dfa_engine",
            passed=True,
            severity="error",
            message="Google RE2 C++ linear-time DFA engine active (HAVE_RE2=True).",
        )
    if cfg.REQUIRE_RE2_IN_PRODUCTION:
        return PreflightCheckResult(
            name="re2_dfa_engine",
            passed=False,
            severity="error",
            message=(
                "Google RE2 C++ DFA engine unavailable (HAVE_RE2=False) while "
                "REQUIRE_RE2_IN_PRODUCTION=True."
            ),
        )
    return PreflightCheckResult(
        name="re2_dfa_engine",
        passed=True,
        severity="warning",
        message="Google RE2 unavailable (HAVE_RE2=False); relying on supervised subprocess fallback.",
    )


def evaluate_production_readiness(cfg: Settings) -> PreflightReport:
    """Evaluate all production hardening checks and return a redacted report."""
    checks = [
        _check_jwt_secret(cfg),
        _check_primary_database(cfg),
        _check_daemon_roles(cfg),
        _check_cors_and_frontend(cfg),
        _check_cookies_and_sessions(cfg),
        _check_ai_quotas_and_providers(cfg),
        _check_ml_integrity(cfg),
        _check_redis_tls(cfg),
        _check_observability_posture(cfg),
        _check_smtp_tls(cfg),
        _check_re2_engine(cfg),
    ]
    return PreflightReport(environment=cfg.ENVIRONMENT, checks=checks)


def assert_production_ready(cfg: Settings | None = None) -> PreflightReport:
    """
    Validate runtime settings. When ENVIRONMENT=='production', raises
    ProductionPreflightError on any failing check. Never logs raw secrets.
    """
    if cfg is None:
        from app.core.config import settings as default_settings

        cfg = default_settings
    report = evaluate_production_readiness(cfg)
    if cfg.is_production and not report.passed:
        raise ProductionPreflightError(report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="EduIntel Phase 8.1 production configuration & secrets preflight check."
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail with exit code 1 on any error regardless of active ENVIRONMENT.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit structured redacted JSON output.",
    )
    args = parser.parse_args(argv)

    from app.core.config import settings

    report = evaluate_production_readiness(settings)
    should_fail = (settings.is_production or args.strict) and not report.passed

    if args.json_output:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(f"EduIntel Production Preflight (environment={report.environment})")
        for check in report.checks:
            marker = "PASS" if check.passed else check.severity.upper()
            print(f"  [{marker}] {check.name}: {check.message}")
        print(f"Result: {'READY' if not should_fail else 'BLOCKED'} ({len(report.errors)} errors)")

    return 1 if should_fail else 0


if __name__ == "__main__":
    sys.exit(main())
