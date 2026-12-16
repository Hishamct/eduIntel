# EduIntel AI — Production Incident Response Runbook

**Target Stack:** FastAPI (`eduintel-backend`), ARQ Workers (`dispatcher` / `worker` / `reaper`), PostgreSQL 16 Multi-AZ, Redis 7.x (`noeviction`), Caddy TLS 1.3 Edge, Prometheus + Alertmanager + Grafana + Jaeger + Sentry + Langfuse.  
**Alerting Config:** [`observability/prometheus/alerts.yml`](../../observability/prometheus/alerts.yml) & [`observability/alertmanager/alertmanager.yml`](../../observability/alertmanager/alertmanager.yml).

---

## 1. Alertmanager Severity Tiers & Inhibition Rules

| Severity | Receiver | Initial Wait (`group_wait`) | Repeat Interval | Response SLA |
|---|---|---:|---:|---|
| `critical` | `critical-oncall` | `15s` | `1h` | Acknowledge `< 5m`; mitigate `< 15m` |
| `warning` | `ops-warnings` | `30s` | `4h` | Investigate `< 30m` |

### Configured Alertmanager Inhibition Rules
1. **Backend Down Suppresses Downstream Noise:** When `EduIntelBackendDown` (`severity="critical"`) is firing, all `severity="warning"` alerts on the same `job` are inhibited automatically so on-call is not flooded with synthetic 5xx/latency warnings.
2. **Redis Outage Suppresses Heartbeat Noise:** When `EduIntelRedisUnreachable` (`severity="critical"`) is firing, `EduIntelWorkerDaemonMissing` is inhibited because daemon heartbeats reside in Redis (`eduintel:{env}:global:worker_health:{role}`).

---

## 2. Emergency Commands (Quick Reference)

```bash
# Engage read-only quiescence mode (blocks HTTP mutating writes with 503 + pauses dispatcher/reaper sweeps)
touch "${MAINTENANCE_FLAG_PATH:-/tmp/eduintel_maintenance.flag}"

# Release quiescence mode
rm -f "${MAINTENANCE_FLAG_PATH:-/tmp/eduintel_maintenance.flag}"

# Inspect live health endpoints (local/internal network)
curl -fsS http://127.0.0.1:8000/health
curl -fsS http://127.0.0.1:8000/health/redis
curl -fsS "http://127.0.0.1:8000/health/workers?require_daemons=true"

# Inspect Prometheus & Alertmanager rules/alerts locally
docker compose --profile observability exec alertmanager amtool alert
```

---

## 3. Alert Playbooks (All 8 Core Alert Rules)

### 3.1 `EduIntelBackendDown` (`critical`)
- **Trigger:** `up{job="eduintel-backend"} == 0` for `1m`.
- **Impact:** API requests return `502`/`503` at Caddy/ALB; Prometheus cannot scrape `/metrics`.
- **Triage Steps:**
  1. Inspect ECS task stopped reasons or `docker compose -f docker-compose.yml -f docker-compose.prod.yml ps backend`.
  2. Check startup logs for **Phase 8.1 Preflight failure** (`run_startup_preflight_or_exit`), **Google RE2 startup assertion** (`HAVE_RE2`), or **Ed25519 manifest pinning** error.
  3. Confirm PostgreSQL (`postgres:5432`) and Redis (`redis:6379`) health checks pass (`service_healthy`).
- **Mitigation / Rollback:**
  - If caused by a bad deploy or secret rotation mismatch, verify Secrets Manager values match [`35-phase-8-secrets-and-config-contract.md`](../production-readiness/35-phase-8-secrets-and-config-contract.md) and roll back to the previous immutable ECR image tag.

---

### 3.2 `EduIntelHighAPIErrorRate` (`warning`)
- **Trigger:** HTTP `5xx` ratio `> 5%` over `5m`.
- **Impact:** Intermittent user failures across portals or AI streaming endpoints.
- **Triage Steps:**
  1. Filter Sentry issues by `environment` and `X-Correlation-ID`.
  2. Open Grafana Dashboard `01` (API & SLO Overview) to isolate which `route` / `status_class` is spiking.
  3. Inspect backend structured JSON logs by `correlation_id` or trace in Jaeger (`traceparent`).
- **Mitigation:**
  - If errors correlate with a recent migration or code deploy, check `alembic current` against deployed image version; roll back container task definition if needed.

---

### 3.3 `EduIntelHighAPILatencyP95` (`warning`)
- **Trigger:** Route `p95` duration `> 1000ms` over `5m`.
- **Impact:** Slow portal loads; potential client timeouts.
- **Triage Steps:**
  1. Check Grafana Dashboard `01` & `02` (DB Pool & Query Performance) to see whether latency originates in SQL (`statement_timeout = 30000ms`), ChromaDB retrieval, or upstream LLM inference.
  2. Query RDS Slow Query logs (`log_min_duration_statement = 500ms` configured in `infra/terraform/rds.tf`) or open Jaeger trace spans (`GET/POST <route>`).
  3. Confirm SSE streaming endpoints (`flush_interval -1`) are not distorting non-streaming route budgets.
- **Mitigation:**
  - Terminate runaway PostgreSQL queries via `pg_terminate_backend` if holding locks; verify `pg_stat_statements` uses Step 7.6 composite indexes (`Migration 0035`).

---

### 3.4 `EduIntelDBPoolExhaustion` (`critical`)
- **Trigger:** `(eduintel_db_pool_checked_out + eduintel_db_pool_overflow) >= 13` (of `15` max) for `2m`.
- **Impact:** FastAPI handlers block waiting for SQLAlchemy connections (`pool_timeout=30s`), cascading into 504/500 errors.
- **Triage Steps:**
  1. Check Grafana Dashboard `02` for sustained pool saturation alongside open HTTP requests (`http_requests_in_flight`).
  2. Query RDS `pg_stat_activity` to check for long-running transactions, `idle in transaction` sessions, or lock waits (`wait_event_type = 'Lock'`).
  3. Verify **3-phase AI router checkout** hygiene: long-running Gemini/Groq network waits must NOT hold DB sessions.
- **Mitigation:**
  - If blocked on maintenance/heavy write surge, engage `MAINTENANCE_FLAG_PATH` briefly, inspect blocking PIDs in `pg_stat_activity`, or scale ECS backend tasks cautiously while checking RDS `max_connections`.

---

### 3.5 `EduIntelRedisUnreachable` (`critical`)
- **Trigger:** `eduintel_redis_reachable == 0` for `1m`.
- **Impact:** System enters **fail-soft mode**: rate limiters fall back cleanly, distributed 10-stream caps fall back per worker, worker heartbeats vanish, and `OutboxDispatcher` temporarily leaves outbox leases in PostgreSQL for retry.
- **Triage Steps:**
  1. Query `/health/redis` (contains sanitized latency, pool stats, `coordination.failsoft`, and `circuits`).
  2. Verify ElastiCache replication group (`aws_elasticache_replication_group.redis`) failover status, security group ingress (`app` SG -> TCP `6379`), and TLS/`rediss://` auth token.
  3. Confirm Redis has NOT hit `--maxmemory` under `noeviction` (inspect expired key cleanup / TTLs).
- **Mitigation:**
  - Restore Redis connectivity; `RedisManager` self-recovers automatically without restarting Uvicorn.
  - Confirm `JobReaper` (`fn_reap_lost_queued_jobs_batch`) recovers any `QUEUED` jobs dropped during a Redis primary replacement (details in [`backup-and-recovery.md`](./backup-and-recovery.md)).

---

### 3.6 `EduIntelWorkerDaemonMissing` (`critical`)
- **Trigger:** `eduintel_daemon_active_instances == 0` for `2m` (for any `role` in `dispatcher`, `worker`, `reaper`).
- **Impact:** Background RAG PDF ingestion, password resets, or parent report emails stop progressing (`background_jobs` remain `PENDING` or `QUEUED`).
- **Triage Steps:**
  1. Verify `EduIntelRedisUnreachable` is NOT the root cause (inhibited automatically if Redis is down).
  2. Query `GET /health/workers?require_daemons=true` and inspect ECS `workers` service container health / CloudWatch logs (`/ecs/eduintel-prod`).
  3. Run daemon health CLI check (`python -m app.jobs.telemetry --check-role <role>`).
- **Mitigation:**
  - Restart failed daemon container; verify separated DB credentials (`DISPATCHER_DATABASE_URL`, `WORKER_DATABASE_URL`, `REAPER_DATABASE_URL`) in AWS Secrets Manager (`db_daemons`).

---

### 3.7 `EduIntelExternalCircuitOpen` (`warning`)
- **Trigger:** `eduintel_circuit_breaker_state == 2` (`OPEN`) for `1m`.
- **Impact:** Calls to failing upstream (`gemini`, `groq`, `smtp`, etc.) fail fast for `30s` (`CIRCUIT_BREAKER_RESET_TIMEOUT_SECONDS`) before probing `HALF_OPEN`.
- **Triage Steps:**
  1. Check Alert label `circuit` (`gemini`, `groq`, `smtp`) and Grafana Dashboard `04` (AI Provider Latency, Failover & Circuit Breakers).
  2. Inspect `/health/redis` -> `circuits` snapshot and Sentry upstream exception tags.
- **Mitigation:**
  - Confirm provider status page; verify Gemini -> Groq automatic failover is absorbing chat/RAG/worksheet load if `circuit="gemini"`. If `circuit="smtp"`, confirm ARQ jobs reschedule via PostgreSQL `RETRYING` backoff until SMTP recovers.

---

### 3.8 `EduIntelHighAIFallbackRate` (`warning`)
- **Trigger:** `sum(rate(eduintel_ai_fallback_total[5m])) > 0.2` req/sec for `3m`.
- **Impact:** High traffic is shifting from Gemini primary to Groq fallback (`429`/`503` upstream instability); monitor Groq quota and Langfuse INR cost tracking.
- **Triage Steps:**
  1. Check Langfuse AI traces & Grafana Dashboard `04`/`05` (AI Quotas & FinOps) for HTTP `429` vs `503` breakdown.
  2. Inspect `tenant_daily_ai_usage` to confirm no single runaway tenant is exhausting shared provider RPM (`ai_query_limiter` rate limits active).
- **Mitigation:**
  - Verify Gemini API quota limits in Google Cloud / AI Studio; tighten per-tenant quota plan if abusive automated traffic is detected.

---

## 4. Real-Time WebSocket Scaling & Failover Operations (Phase 9 Step 9.8)

- **Live Readiness & Drop Triage (`GET /health/ws` & `/metrics`):**
  - Inspect `GET /health/ws` (`enabled`, `draining`, `pubsub_connected`, `active_connections`, `active_users`, `active_institutions`, `active_rooms`) and Prometheus metrics (`eduintel_ws_connections_active`, `eduintel_ws_pubsub_connected`, `eduintel_ws_pubsub_reconnects_total`, `eduintel_ws_messages_dropped_total{reason="queue_full"}`).
- **Pilot School Single-NAT Burst Sizing (`RATE_LIMIT_WS_TICKET` / `RATE_LIMIT_WS_HANDSHAKE`):**
  - Default limits (`30` ticket requests/min and `60` WS handshakes/min per resolved client IP) protect public internet ingress cleanly. When onboarding schools whose classrooms share one public NAT IP during morning bell or live exam launches (`> 60` simultaneous logins/minute), raise `RATE_LIMIT_WS_TICKET` / `RATE_LIMIT_WS_HANDSHAKE` alongside `WS_MAX_CONNECTIONS_PER_WORKER=2000` and scale Uvicorn/ECS tasks cleanly.
- **Redis Pub/Sub Outage & Auto-Recovery:**
  - If `eduintel_ws_pubsub_connected == 0`, same-worker socket delivery continues fail-soft locally while `RedisPubSubRelay` retries `PSUBSCRIBE` with capped exponential backoff (`WS_PUBSUB_RECONNECT_MAX_SECONDS=5.0`). Once Redis returns, `run_heartbeat_sweep()` automatically restores ZSET presence/room leases via chunked `100`-command pipelines (`renew_connections` / `renew_rooms`).
- **Repeatable Live Multi-Worker Stress Verification:**
  - Run `cd backend && ./venv/bin/python scripts/ws_load_test.py --connections 1050 --workers 2` to validate multi-worker ticket auth, cross-worker Pub/Sub fan-out latency, tenant isolation, and clean socket/RSS drain before production releases.
