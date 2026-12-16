# Phase 8 Step 8.1: Runtime Secrets Contract & Fail-Closed Production Preflight

> **Document ID:** `EDUINTEL-PHASE-8-STEP-1`  
> **Phase:** Phase 08 — Production Deployment, Hardening & Pilot Launch  
> **Status:** 🟢 **Verified & Completed (2026-12-13)**

---

## 1. Objective & Scope

Ensure EduIntel **fails closed before serving any live traffic** when `ENVIRONMENT=production` is configured with missing secrets, weak JWT/AES-GCM keys, reused database roles, unsafe CORS origins, insecure cookies/Redis settings, or misconfigured ML/AI/observability flags—while preserving seamless developer ergonomics in `development` and `testing`.

---

## 2. Implemented Changes

1. **Dynamic Environment & CORS Settings (`backend/app/core/config.py`, `backend/app/main.py`):**
   - Added strict `ENVIRONMENT` normalization and allowlist validation (`{"development", "testing", "staging", "production"}`).
   - Replaced hardcoded origins in `CORSMiddleware` (removing bare IP `http://13.205.55.115` and dev localhost hardcoding) with configurable `Settings.CORS_ORIGINS` (supports comma-separated or JSON array environment values).
   - Added `ALLOW_INSECURE_INTERNAL_REDIS: bool = False` (explicit private VPC opt-in acknowledgment for non-TLS internal Redis) and `PREFLIGHT_STRICT_IN_PRODUCTION: bool = True`.

2. **Unified Fail-Closed Production Preflight (`backend/app/core/preflight.py`):**
   - Implemented `mask_database_url()` (and reused `mask_redis_url()`) so diagnostics, CLI output, and `ProductionPreflightError` never print plaintext credentials or secrets.
   - Implemented 10 structured readiness checks (`evaluate_production_readiness()` / `assert_production_ready()`):
     1. `jwt_and_envelope_secret`: Requires `len(JWT_SECRET_KEY) >= 32` and rejects placeholder tokens (`changeme`, `dev-secret`, `test-secret`, etc.) since `JWT_SECRET_KEY` both signs auth tokens and derives AES-256-GCM email job envelope keys (`app/jobs/crypto.py`).
     2. `primary_database_url`: Enforces PostgreSQL DSN scheme (`postgresql*`, forbids `sqlite`) and rejects weak default DB passwords.
     3. `daemon_database_roles`: Requires `DISPATCHER_DATABASE_URL`, `WORKER_DATABASE_URL`, and `REAPER_DATABASE_URL` with **distinct PostgreSQL usernames** from primary `DATABASE_URL` (`eduintel_app`) and from each other.
     4. `cors_and_frontend_origins`: Enforces exact `https://` origins (forbids `*`, `http://`, and loopback hosts) for both `FRONTEND_BASE_URL` and `CORS_ORIGINS`.
     5. `auth_cookies_and_sessions`: Forbids `AUTH_COOKIE_SECURE=False`, invalid `SameSite`, and `USE_IN_MEMORY_SESSION_STORE=True`.
     6. `ai_quotas_and_providers`: Forbids `ALLOW_UNMETERED_AI_TEST_BYPASS=True`, requires `ENABLE_TENANT_AI_QUOTAS=True`, and rejects placeholder `GEMINI_API_KEY` / `GROQ_API_KEY`.
     7. `ml_supply_chain_integrity`: Requires `ML_MODEL_TRUST_DEV_KEYS=False`, non-empty `ML_MODEL_TRUSTED_KEY_FINGERPRINTS`, and resolvable signing public key material.
     8. `redis_tls_posture`: Requires `rediss://` unless private-VPC `ALLOW_INSECURE_INTERNAL_REDIS=True` is explicitly acknowledged.
     9. `observability_security`: Requires `PROMETHEUS_METRICS_TOKEN` (`>= 16` chars), Sentry privacy invariants (`SENTRY_INCLUDE_LOCAL_VARIABLES=False`, `SENTRY_TRACES_SAMPLE_RATE=0.0`), Langfuse keys + `LANGFUSE_LOG_CONTENT=False` (DPDP), and OTel collector endpoint when enabled.
     10. `smtp_tls_security`: Requires `SMTP_USE_TLS=True` and non-placeholder SMTP credentials on non-local relays.
   - Wired `assert_production_ready(settings)` at the entry of `lifespan()` in `backend/app/main.py` and exposed CLI `python -m app.core.preflight [--strict] [--json]`.

3. **Zero-Secret Templates & Git Hygiene:**
   - Updated root `.gitignore` to exclude `.env` and `.env.*` across the entire repository while allowing `!.env.example` and `!.env.*.example`.
   - Added [`backend/.env.example`](../../backend/.env.example), [`backend/.env.production.example`](../../backend/.env.production.example), and [`frontend/.env.example`](../../frontend/.env.example) using strictly GitLeaks-safe non-secret template placeholders (`<FROM_AWS_SECRETS_MANAGER>`).

---

## 3. Secrets Manager & Key Rotation Operations Contract

1. **AWS Secrets Manager / Vault Runtime Injection:** Store database passwords, `JWT_SECRET_KEY`, `GEMINI_API_KEY`, `GROQ_API_KEY`, `SMTP_PASSWORD`, `PROMETHEUS_METRICS_TOKEN`, `SENTRY_DSN`, and `LANGFUSE_*` exclusively in AWS Secrets Manager (or HashiCorp Vault) and inject them into container task definitions at boot—never bake `.env.production` into Docker images.
2. **Pre-Boot Verification Command:**
   ```bash
   python -m app.core.preflight --strict --json
   ```
3. **JWT + Envelope Rotation Window Note:** Because `app/jobs/crypto.py` derives transient password-reset/activation AES-256-GCM envelope keys from `JWT_SECRET_KEY`, drain queued auth-email jobs (`SELECT count(*) FROM background_jobs WHERE job_type IN ('auth.password_reset_email', 'admin.invitation_email') AND status IN ('PENDING','DISPATCHING','QUEUED')`) before rotating `JWT_SECRET_KEY` (or schedule rotation during low-traffic maintenance windows).
