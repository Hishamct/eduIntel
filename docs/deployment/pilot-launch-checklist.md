# EduIntel AI — Production Pilot Launch & Go-Live Checklist

**Target:** Multi-Tenant SaaS Production Deployment (AWS ECS Fargate + RDS PostgreSQL 16 + ElastiCache Redis 7.1 + S3 KMS + Caddy TLS 1.3)  
**Preconditions:** Phases 00–07 & Steps 8.1–8.5 completed; CI `release_gates` green.

---

## Stage 1 — Pre-Deploy Infrastructure & Secrets Verification
- [ ] **Terraform Provisioned (`infra/terraform/`):** VPC, private subnets, S3 VPC endpoint, KMS key (`aws_kms_key.eduintel`), RDS PostgreSQL 16 Multi-AZ (`rds.force_ssl = 1`), ElastiCache Redis 7.1 (`maxmemory-policy = noeviction`, TLS), Secrets Manager secrets (`db_app`, `db_daemons`, `runtime_secrets`, `observability_secrets`), ECR repositories, TLS 1.3 ALB, and ECS Fargate services applied cleanly.
- [ ] **PostgreSQL Least-Privilege Roles Initialized:** Database cluster contains separated `eduintel_app` (`NOBYPASSRLS`), `eduintel_job_definer`, `eduintel_dispatcher`, `eduintel_worker`, and `eduintel_reaper` roles with `CREATE` revoked on `public` (see Phase 6.2 ownership preflight).
- [ ] **ML Trust-Anchor Fingerprint Pinned:** `ML_MODEL_TRUSTED_KEY_FINGERPRINTS` matches the SHA-256 fingerprint of `model_signing_public_key.pem`; `ML_MODEL_TRUST_DEV_KEYS=false`.
- [ ] **Fail-Closed Startup Preflight (`Step 8.1`):**
  ```bash
  python -m app.core.preflight
  # Expected: Exit 0 across all 10 production domains (JWT, Postgres roles, CORS, Cookies, ML, Quotas, Redis TLS, RE2, Observability)
  ```
- [ ] **Container Security & Google RE2 (`Step 8.2 / 8.6`):** CI `release_gates` green — `appuser` (`10001`), zero `gcc`, `HAVE_RE2=True`, 52+ guardrail patterns verified, zero fixable `CRITICAL` Trivy CVEs.

---

## Stage 2 — Database Migration & Quiescent Backup Baseline
- [ ] **Run Alembic Upgrade to Head (`f6a7b8c9d0e1`):**
  ```bash
  alembic upgrade head
  alembic current
  ```
- [ ] **Verify Bidirectional & Sandbox DR Readiness:** Confirm `scripts/verify_migrations.sh` and `scripts/backup.sh` / `scripts/restore.sh` ran against staging/sandbox (empirical `RTO < 15m`, `FORCE RLS` across tenant tables, Ed25519 signature checks green).

---

## Stage 3 — Platform Admin Bootstrap & Pilot School Onboarding
- [ ] **Provision Initial Platform Admin (Offline CLI — no public signup):**
  ```bash
  python scripts/create_platform_admin.py --email ops-admin@eduintelai.in --name "Platform Ops"
  ```
- [ ] **Onboard Pilot Coaching Institute (`POST /institutions`):**
  - Log into `/platform-admin` or call `POST /institutions` with institution `name`, `slug`, `contact_email`, and initial school `admin_email`.
  - Verify single-use 48-hour SHA-256 activation token delivery (SMTP or one-time break-glass admin handoff) and verify initial admin activates account before login.
- [ ] **Configure Subscription AI Quota & Pricing (`Observability / FinOps`):**
  - Confirm active `ai_pricing_versions` & `ai_pricing_activations` record exists cleanly.
  - Provision pilot institution's `tenant_ai_quotas` row (`STARTER` / `PROFESSIONAL` / `ENTERPRISE`) so student/teacher AI portals do not fail closed with `TENANT_QUOTA_NOT_CONFIGURED`.
- [ ] **Verify Pilot Data Isolation:** Run read check confirming pilot tenant data is strictly partitioned via `FORCE ROW LEVEL SECURITY` (`institution_id`).

---

## Stage 4 — Post-Deploy Live Smoke & Observability Verification
- [ ] **Execute Zero-Mutation Production Smoke Suite:**
  ```bash
  python3 scripts/prod_smoke_test.py \
    --base-url https://eduintelai.in \
    --api-prefix /api \
    --expect-edge-headers \
    --require-daemons \
    --metrics-url http://127.0.0.1:8000/metrics \
    --metrics-token "$PROMETHEUS_METRICS_TOKEN" \
    --admin-email ops-admin@eduintelai.in \
    --admin-password "$PILOT_ADMIN_PASSWORD"
  ```
  - Assert exit code `0`: `/health`, `/health/redis`, `/health/workers?require_daemons=true`, `/auth/signup` (`403`), Caddy edge headers (`nosniff`, `DENY`, `CSP`, absent `Server`), `/api/metrics` blocked (`404`), private `/metrics` Bearer auth (`200`), and read-only admin auth roundtrip all pass cleanly.
- [ ] **Observability Stack Live Check:**
  - Prometheus `up{job="eduintel-backend"} == 1`.
  - Alertmanager receivers (`critical-oncall` / `ops-warnings`) tested (`amtool check-config` green; test notification delivered cleanly).
  - Grafana dashboards `01`–`08` populated; Jaeger spans and Langfuse/Sentry PII-scrubbed telemetry confirmed.

---

## Stage 5 — Instant Go / No-Go & Rollback Triggers
Abort pilot traffic cutover immediately (`MAINTENANCE_FLAG_PATH` engage or rollback ECS task definition to previous digest) if **any** condition triggers:
1. `scripts/prod_smoke_test.py` returns non-zero.
2. Any `severity="critical"` alert fires (`EduIntelBackendDown`, `EduIntelDBPoolExhaustion`, `EduIntelRedisUnreachable`, `EduIntelWorkerDaemonMissing`).
3. Cross-tenant isolation anomaly, unexpected `5xx > 1%` surge, or unapproved Ed25519 manifest mismatch.
4. For bad schema releases, execute `aws rds restore-db-instance-to-point-in-time` per [`docs/operations/backup-and-recovery.md`](../operations/backup-and-recovery.md) §6.1.
