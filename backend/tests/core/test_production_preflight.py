"""
backend/tests/core/test_production_preflight.py

Phase 8 Step 8.1 tests for runtime secrets contracts, CORS settings wiring,
credential redaction, and fail-closed production preflight validation.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.core.preflight import (
    ProductionPreflightError,
    assert_production_ready,
    evaluate_production_readiness,
    mask_database_url,
)
from app.core.preflight import (
    main as preflight_main,
)
from app.main import app


def _make_valid_production_settings(**overrides: object) -> Settings:
    """Build a valid production Settings object without mutating global app state."""
    base: dict[str, object] = {
        "ENVIRONMENT": "production",
        "FRONTEND_BASE_URL": "https://app.eduintelai.in",
        "CORS_ORIGINS": ["https://app.eduintelai.in", "https://www.eduintelai.in"],
        "DATABASE_URL": "postgresql+asyncpg://eduintel_app:StrongAppPass99!@rds.internal:5432/eduintel",
        "DISPATCHER_DATABASE_URL": "postgresql+asyncpg://eduintel_dispatcher:StrongDispPass99!@rds.internal:5432/eduintel",
        "WORKER_DATABASE_URL": "postgresql+asyncpg://eduintel_worker:StrongWorkPass99!@rds.internal:5432/eduintel",
        "REAPER_DATABASE_URL": "postgresql+asyncpg://eduintel_reaper:StrongReapPass99!@rds.internal:5432/eduintel",
        "REDIS_URL": "rediss://:StrongRedisToken99@cache.internal:6379/0",
        "ALLOW_INSECURE_INTERNAL_REDIS": False,
        "JWT_SECRET_KEY": "A_Very_Strong_Random_JWT_Secret_Over_32_Characters_Long_998877",
        "AUTH_COOKIE_SECURE": True,
        "AUTH_COOKIE_SAMESITE": "strict",
        "USE_IN_MEMORY_SESSION_STORE": False,
        "GEMINI_API_KEY": "prod-gemini-credential-value-8877",
        "GROQ_API_KEY": "prod-groq-credential-value-8877",
        "ENABLE_TENANT_AI_QUOTAS": True,
        "ALLOW_UNMETERED_AI_TEST_BYPASS": False,
        "ML_MODEL_TRUST_DEV_KEYS": False,
        "ML_MODEL_SIGNING_PUBLIC_KEY_PATH": "app/ml/models/model_signing_public_key.pem",
        "ML_MODEL_TRUSTED_KEY_FINGERPRINTS": [
            "3aa4fa48c199f6c741b8f5adade778519453b6bf36acebfd7f57ba958db3e634"
        ],
        "PROMETHEUS_METRICS_ENABLED": True,
        "PROMETHEUS_METRICS_TOKEN": "ProdScrapeBearerToken123456",
        "SENTRY_ENABLED": True,
        "SENTRY_DSN": "https://key@o123.ingest.sentry.io/456",
        "SENTRY_INCLUDE_LOCAL_VARIABLES": False,
        "SENTRY_TRACES_SAMPLE_RATE": 0.0,
        "LANGFUSE_ENABLED": True,
        "LANGFUSE_PUBLIC_KEY": "lf-pk-live-99887766",
        "LANGFUSE_SECRET_KEY": "lf-sk-live-99887766",
        "LANGFUSE_LOG_CONTENT": False,
        "OTEL_ENABLED": True,
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://otel-collector:4317",
        "SMTP_HOST": "email-smtp.ap-south-1.amazonaws.com",
        "SMTP_PORT": 587,
        "SMTP_USER": "AKIA_PROD_SMTP_USER_88",
        "SMTP_PASSWORD": "StrongSmtpPassword99!",
        "EMAIL_FROM": "noreply@eduintelai.in",
        "SMTP_USE_TLS": True,
        "REQUIRE_RE2_IN_PRODUCTION": False,
    }
    base.update(overrides)
    return Settings(**base)


class TestConfigValidatorsAndCORS:
    def test_environment_rejects_unknown_mode(self):
        with pytest.raises(ValidationError, match="Invalid ENVIRONMENT"):
            Settings(
                DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/db",
                JWT_SECRET_KEY="dev-only-jwt",
                GEMINI_API_KEY="k",
                GROQ_API_KEY="k",
                SMTP_HOST="localhost",
                SMTP_USER="u",
                SMTP_PASSWORD="p",
                EMAIL_FROM="a@b.com",
                ENVIRONMENT="invalid-env",
            )

    def test_cors_origins_parses_comma_separated_and_json_formats(self):
        s_csv = _make_valid_production_settings(
            CORS_ORIGINS="https://a.eduintel.in/ , https://b.eduintel.in"
        )
        assert s_csv.CORS_ORIGINS == ["https://a.eduintel.in", "https://b.eduintel.in"]

        s_json = _make_valid_production_settings(
            CORS_ORIGINS='["https://c.eduintel.in/", "https://d.eduintel.in"]'
        )
        assert s_json.CORS_ORIGINS == ["https://c.eduintel.in", "https://d.eduintel.in"]

    def test_fastapi_cors_middleware_reads_dynamic_settings(self):
        cors_mw = [m for m in app.user_middleware if m.cls.__name__ == "CORSMiddleware"]
        assert len(cors_mw) == 1
        assert "http://13.205.55.115" not in cors_mw[0].kwargs["allow_origins"]


class TestDatabaseMaskingAndRedaction:
    def test_mask_database_url_hides_password_and_preserves_role_and_host(self):
        masked = mask_database_url(
            "postgresql+asyncpg://eduintel_app:TopSecretPassword99!@db.prod.internal:5432/eduintel"
        )
        assert "TopSecretPassword99!" not in masked
        assert "eduintel_app:***@db.prod.internal:5432/eduintel" in masked
        assert mask_database_url(None) == "<unset>"
        assert mask_database_url("not a valid url") == "<redacted-db-url>"

    def test_preflight_errors_never_leak_raw_secret_values(self):
        secret_jwt = "short-weak-secret"
        secret_db_pwd = "password"
        cfg = _make_valid_production_settings(
            JWT_SECRET_KEY=secret_jwt,
            DATABASE_URL=f"postgresql+asyncpg://eduintel_app:{secret_db_pwd}@rds:5432/eduintel",
            PROMETHEUS_METRICS_TOKEN="tiny",
        )
        with pytest.raises(ProductionPreflightError) as exc_info:
            assert_production_ready(cfg)
        err_text = str(exc_info.value)
        assert secret_jwt not in err_text
        assert "tiny" not in err_text


class TestProductionPreflightDomains:
    def test_valid_production_config_passes_all_checks(self, monkeypatch):
        monkeypatch.setattr("app.guardrails.redos_guard.HAVE_RE2", True)
        cfg = _make_valid_production_settings(REQUIRE_RE2_IN_PRODUCTION=True)
        report = assert_production_ready(cfg)
        assert report.passed is True
        assert len(report.checks) == 11
        assert report.errors == []

    def test_missing_re2_in_production_fails_closed_when_required(self, monkeypatch):
        monkeypatch.setattr("app.guardrails.redos_guard.HAVE_RE2", False)
        cfg = _make_valid_production_settings(REQUIRE_RE2_IN_PRODUCTION=True)
        with pytest.raises(ProductionPreflightError, match="re2_dfa_engine"):
            assert_production_ready(cfg)

    def test_non_production_mode_does_not_raise_even_with_dev_settings(self):
        cfg = _make_valid_production_settings(
            ENVIRONMENT="development",
            JWT_SECRET_KEY="short",
            DISPATCHER_DATABASE_URL=None,
            CORS_ORIGINS=["http://localhost:5173"],
            FRONTEND_BASE_URL="http://localhost:5173",
            ENABLE_TENANT_AI_QUOTAS=False,
            ML_MODEL_TRUST_DEV_KEYS=True,
            PROMETHEUS_METRICS_TOKEN=None,
            REDIS_URL="redis://localhost:6379/0",
        )
        report = assert_production_ready(cfg)
        assert report.passed is False
        assert len(report.errors) >= 6

    @pytest.mark.parametrize(
        ("field", "value", "expected_check"),
        [
            ("JWT_SECRET_KEY", "too_short", "jwt_and_envelope_secret"),
            ("JWT_SECRET_KEY", "changeme_" + "x" * 30, "jwt_and_envelope_secret"),
            ("DATABASE_URL", "sqlite+aiosqlite:///./dev.db", "primary_database_url"),
            (
                "DATABASE_URL",
                "postgresql+asyncpg://eduintel_app:postgres@rds.internal:5432/eduintel",
                "primary_database_url",
            ),
            ("DISPATCHER_DATABASE_URL", None, "daemon_database_roles"),
            (
                "WORKER_DATABASE_URL",
                "postgresql+asyncpg://eduintel_app:StrongPass99!@rds.internal:5432/eduintel",
                "daemon_database_roles",
            ),
            (
                "REAPER_DATABASE_URL",
                "postgresql+asyncpg://eduintel_dispatcher:StrongPass99!@rds.internal:5432/eduintel",
                "daemon_database_roles",
            ),
            ("CORS_ORIGINS", ["https://localhost:5173"], "cors_and_frontend_origins"),
            ("CORS_ORIGINS", ["https://*.eduintelai.in"], "cors_and_frontend_origins"),
            ("CORS_ORIGINS", ["http://app.eduintelai.in"], "cors_and_frontend_origins"),
            ("AUTH_COOKIE_SECURE", False, "auth_cookies_and_sessions"),
            ("AUTH_COOKIE_SAMESITE", "none", "auth_cookies_and_sessions"),
            ("USE_IN_MEMORY_SESSION_STORE", True, "auth_cookies_and_sessions"),
            ("ENABLE_TENANT_AI_QUOTAS", False, "ai_quotas_and_providers"),
            ("GEMINI_API_KEY", "changeme", "ai_quotas_and_providers"),
            ("ML_MODEL_TRUST_DEV_KEYS", True, "ml_supply_chain_integrity"),
            (
                "ML_MODEL_SIGNING_PUBLIC_KEY_PATH",
                "/nonexistent/missing_public_key.pem",
                "ml_supply_chain_integrity",
            ),
            ("REDIS_URL", "redis://cache.internal:6379/0", "redis_tls_posture"),
            ("PROMETHEUS_METRICS_TOKEN", None, "observability_security"),
            ("SENTRY_DSN", None, "observability_security"),
            ("SENTRY_INCLUDE_LOCAL_VARIABLES", True, "observability_security"),
            ("SENTRY_TRACES_SAMPLE_RATE", 0.25, "observability_security"),
            ("LANGFUSE_SECRET_KEY", "", "observability_security"),
            ("LANGFUSE_LOG_CONTENT", True, "observability_security"),
            ("OTEL_EXPORTER_OTLP_ENDPOINT", None, "observability_security"),
            ("SMTP_USE_TLS", False, "smtp_tls_security"),
            ("SMTP_PASSWORD", "password", "smtp_tls_security"),
        ],
    )
    def test_individual_production_failure_gates(self, field: str, value: object, expected_check: str):
        cfg = _make_valid_production_settings(**{field: value})
        report = evaluate_production_readiness(cfg)
        failed_names = {c.name for c in report.errors}
        assert expected_check in failed_names
        with pytest.raises(ProductionPreflightError):
            assert_production_ready(cfg)

    def test_internal_vpc_redis_ack_downgrades_tls_error_to_warning(self):
        cfg = _make_valid_production_settings(
            REDIS_URL="redis://redis.internal:6379/0",
            ALLOW_INSECURE_INTERNAL_REDIS=True,
        )
        report = assert_production_ready(cfg)
        assert report.passed is True
        assert any(w.name == "redis_tls_posture" for w in report.warnings)


class TestPreflightCLIAndTemplates:
    def test_cli_json_and_strict_exit_codes(self, monkeypatch, capsys):
        monkeypatch.setattr("app.core.config.settings", _make_valid_production_settings())
        exit_ok = preflight_main(["--strict", "--json"])
        out_ok = json.loads(capsys.readouterr().out)
        assert exit_ok == 0
        assert out_ok["passed"] is True
        assert out_ok["error_count"] == 0

        bad_cfg = _make_valid_production_settings(
            ENVIRONMENT="development",
            PROMETHEUS_METRICS_TOKEN=None,
        )
        monkeypatch.setattr("app.core.config.settings", bad_cfg)
        # Non-strict succeeds in development
        assert preflight_main([]) == 0
        capsys.readouterr()
        # --strict blocks even in development when production errors exist
        assert preflight_main(["--strict"]) == 1

    def test_subprocess_cli_runs_cleanly_in_dev(self):
        backend_dir = Path(__file__).resolve().parents[2]
        res = subprocess.run(
            [sys.executable, "-m", "app.core.preflight", "--json"],
            cwd=str(backend_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0
        payload = json.loads(res.stdout)
        assert "checks" in payload
        assert len(payload["checks"]) == 11

    def test_env_templates_and_gitignore_exist_without_live_secrets(self):
        repo_root = Path(__file__).resolve().parents[3]
        gitignore_text = (repo_root / ".gitignore").read_text(encoding="utf-8")
        assert ".env.*" in gitignore_text
        assert "!.env.*.example" in gitignore_text

        prod_template = (repo_root / "backend" / ".env.production.example").read_text(encoding="utf-8")
        dev_template = (repo_root / "backend" / ".env.example").read_text(encoding="utf-8")
        fe_template = (repo_root / "frontend" / ".env.example").read_text(encoding="utf-8")
        assert "ENVIRONMENT=production" in prod_template
        assert "ML_MODEL_TRUST_DEV_KEYS=false" in prod_template
        assert "LANGFUSE_LOG_CONTENT=false" in prod_template
        assert "DISPATCHER_DATABASE_URL=" in prod_template
        assert "PROMETHEUS_METRICS_TOKEN=" in prod_template
        assert "CORS_ORIGINS=" in dev_template
        assert "VITE_SENTRY_DSN=" in fe_template
        # Guard against accidentally pasting real Google AI / Groq / JWT tokens
        for forbidden_prefix in ("AIzaSy", "gsk_", "eyJ"):
            assert forbidden_prefix not in prod_template
            assert forbidden_prefix not in dev_template

    def test_main_lifespan_preflight_blocks_misconfigured_production(self, monkeypatch):
        from unittest.mock import AsyncMock

        from fastapi.testclient import TestClient

        bad_cfg = _make_valid_production_settings(
            PROMETHEUS_METRICS_TOKEN=None,
            PREFLIGHT_STRICT_IN_PRODUCTION=True,
        )
        monkeypatch.setattr("app.main.settings", bad_cfg)
        monkeypatch.setattr("app.main.verify_unprivileged_db_user", AsyncMock(return_value=None))
        with pytest.raises(ProductionPreflightError):
            with TestClient(app):
                pass

    def test_unused_simple_namespace_compatibility(self):
        fake = SimpleNamespace(ENVIRONMENT="development")
        assert fake.ENVIRONMENT == "development"
