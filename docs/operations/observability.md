# EduIntel AI — Observability, Telemetry & Cost Accounting

This document specifies the observability framework, LLM cost telemetry, LangGraph agent tracing, and audit logging architecture for EduIntel AI on branch `develop/production-readiness`.

---

## 1. Observability Architecture Overview

The observability subsystem ([`backend/app/observability/`](file:///home/dell/projects/eduIntel/backend/app/observability/)) captures real-time operational telemetry across three core dimensions:

```mermaid
flowchart TD
    subgraph ObservabilityLayer ["Observability Subsystem"]
        CostTelemetry["1. Token & Cost Telemetry<br><i>Tracks LLM tokens & converts to ₹ INR</i>"]
        AgentTraces["2. Agent Execution Traces<br><i>Captures LangGraph node transitions & latency</i>"]
        AuditTrails["3. Safety & Audit Trail<br><i>Logs PII redaction counts & injection flags</i>"]
    end

    subgraph RelationalDB ["PostgreSQL Relational Tables"]
        CostTable["llm_cost_logs<br><i>input_tokens, output_tokens, cost_inr</i>"]
        TraceTable["agent_trace_logs<br><i>session_id, node_name, tool_name, latency</i>"]
        AuditTable["audit_logs<br><i>action, pii_redactions_count, injection_detected</i>"]
    end

    subgraph Dashboards ["Admin Observability UI"]
        AdminDashboard["/admin/dashboard & /api/observability/*"]
    end

    CostTelemetry --> CostTable
    AgentTraces --> TraceTable
    AuditTrails --> AuditTable

    CostTable --> AdminDashboard
    TraceTable --> AdminDashboard
    AuditTable --> AdminDashboard
```

---

## 2. LLM Token Telemetry & INR Cost Accounting

Because commercial LLM providers charge per token, unmonitored agent loops can cause unexpected expenses. EduIntel instruments every model call through [`backend/app/core/llm_client.py`](file:///home/dell/projects/eduIntel/backend/app/core/llm_client.py) and records the telemetry:

### 2.1. Cost Calculation Formula
For Google Gemini (`gemini-3.6-flash`):
- Input tokens rate: $\approx \$0.075 \text{ per } 1\text{M tokens}$ ($\approx ₹0.00625 \text{ per } 1\text{k tokens}$).
- Output tokens rate: $\approx \$0.30 \text{ per } 1\text{M tokens}$ ($\approx ₹0.025 \text{ per } 1\text{k tokens}$).
- Current USD to INR conversion: Fixed at ₹83.50 per USD (configurable in `Settings`).

$$\text{Cost (₹)} = \left(\frac{\text{Input Tokens}}{1{,}000{,}000} \times \$0.075 + \frac{\text{Output Tokens}}{1{,}000{,}000} \times \$0.30\right) \times 83.50$$

### 2.2. Cost Reporting Endpoints
Administrators query financial burn rates via `/api/observability/costs`:
```json
{
  "period": "October 2026",
  "total_tokens_consumed": 284500,
  "total_cost_inr": 4.12,
  "requests_by_provider": {
    "gemini": 412,
    "groq_fallback": 6
  },
  "top_cost_modules": [
    {"module": "rag_doubts", "cost_inr": 2.45},
    {"module": "admin_assistant", "cost_inr": 1.15},
    {"module": "parent_reports", "cost_inr": 0.52}
  ]
}
```

---

## 3. LangGraph Agent Trace Logging

Autonomous agents require node-level visibility to debug loops, tool failures, and latency spikes.

### 3.1. `agent_trace_logs` Table Schema
Every state transition inside the Admin Assistant or Portal Assistant writes a row:

| Column | Type | Description |
|---|---|---|
| `id` | UUID | Primary key |
| `session_id` | VARCHAR(100) | Unique conversation session identifier |
| `agent_name` | VARCHAR(100) | Name of agent (`admin_assistant` or `portal_assistant`) |
| `node_name` | VARCHAR(100) | State graph node executed (e.g. `agent_node`, `tool_node`) |
| `tool_name` | VARCHAR(100) | Specific tool invoked (e.g. `query_fee_summary`), null if direct LLM node |
| `execution_seconds`| NUMERIC(6,3) | Wall-clock execution time for this specific node |
| `input_tokens` | INTEGER | Tokens consumed in this step |
| `output_tokens`| INTEGER | Tokens generated in this step |
| `cost_inr` | NUMERIC(8,4) | INR expenditure for this step |
| `created_at` | TIMESTAMPTZ | UTC timestamp |

### 3.2. Querying Agent Traces
Administrators query recent execution graphs via `/api/observability/traces?session_id={id}` to inspect tool inputs and outputs during debugging.

---

## 4. Safety & Audit Trail

The append-only `audit_logs` table provides a chronological record of security and administrative events:
- User login attempts and failures
- Prompt injection triggers
- PII redaction event counts
- Socratic redirection events

---

## 5. Phase 5 Dual-Ledger FinOps Subsystem & Automated Reconciliation

Phase 5 Step 3.6 Stage 7 transformed the rudimentary cost logging table into a dual-ledger, production-grade FinOps subsystem:

### 5.1 Dual-Ledger Relational Models (Migrations 0029–0032)
1. **`tenant_ai_quotas`:** Configures daily token limits, monthly budgets in INR, quota timezone, and subscription tier (`STARTER`, `PROFESSIONAL`, `ENTERPRISE`, `UNLIMITED`).
2. **`tenant_daily_ai_usage` & `tenant_daily_category_usage`:** Aggregate daily consumption counters separating total tokens from monetary INR costs across categories (`STUDENT_ASSISTANT`, `ADMIN_ASSISTANT`, `RAG_QUERY`, `ML_PREDICTION`).
3. **`ai_pricing_versions` & `ai_pricing_activations`:** Dynamic, version-controlled pricing matrices defining per-million token rates for prompt and candidate tokens with sequence-ordered activations.
4. **`ai_token_reservations` & `ai_provider_attempts`:** Full lifecycle tracking of pre-flight reservations (`PENDING` $\to$ `COMMITTED` / `REJECTED` / `EXPIRED` / `SWEPT`) with provider attempt latencies, finish reasons, and HTTP statuses.
5. **`tenant_quota_provisioning_logs`:** Immutable audit trail governed by a PostgreSQL trigger blocking `UPDATE` or `DELETE` operations.

### 5.2 Canonical Lock Hierarchy & Replacement Accounting
- **Deadlock-Free State Machine:**
  $$\text{Level 1 } (\text{tenant\_ai\_quotas}) \to \text{Level 2a } (\text{tenant\_daily\_ai\_usage}) \to \text{Level 2b } (\text{tenant\_daily\_category\_usage}) \to \text{Level 3 } (\text{ai\_token\_reservations})$$
- **Replacement Accounting Invariant:** Post-flight settlement replaces the estimated reservation with actual confirmed costs ($\Delta = \text{actual} - \text{estimated}$), eliminating double-counting and artificial quota lockouts.

### 5.3 Automated Reconciliation Sweeper (`QuotaReconciliationSweeper`)
- Automatically identifies stale `PENDING` reservations older than 300 seconds.
- Uses non-blocking row acquisition: `SELECT ... FOR UPDATE SKIP LOCKED`.
- Reconciles abandoned capacity back to tenant balances safely without blocking active user traffic.

### 5.4 Operational FinOps Dashboards
- **Tenant Admin Dashboard (`/admin/finops`):** Real-time daily token utilization, INR burn rate vs monthly budget, category breakdowns, and 80%/100% threshold breach alerts.
- **Platform Admin Dashboard (`/platform-admin/finops`):** Multi-tenant quota provisioning, plan catalog configuration, manual financial adjustments, suspension/resumption, and compliance audit trail inspection.

---

## 6. Phase 6 Worker Observability, Operational Probes & Resilience Telemetry

Phase 6 Step 6.6 adds worker metrics, queue wait/execution latencies, health probes, and clean Phase 07 integration hooks across [`backend/app/jobs/telemetry.py`](file:///home/dell/projects/eduIntel/backend/app/jobs/telemetry.py), [`backend/app/main.py`](file:///home/dell/projects/eduIntel/backend/app/main.py), and [`backend/app/observability/`](file:///home/dell/projects/eduIntel/backend/app/observability/).

### 6.1 Global Operational Health Probes (`GET /health/redis` & `GET /health/workers`)
- **`GET /health/redis`** (unauthenticated): Reports Redis reachability (`200` vs `503`), ping latency, safe connection pool stats, `CoordinationMetrics` snapshots (`stream_reservations_*`, `rate_limit_*`), and circuit-breaker state snapshots (`gemini_llm`, `groq_llm`, `gemini_embeddings`, `smtp_delivery`) from [`backend/app/core/resilience.py`](file:///home/dell/projects/eduIntel/backend/app/core/resilience.py).
- **`GET /health/workers`** (unauthenticated, optional `?require_daemons=true`): Aggregates global label-free Redis telemetry without querying tenant PostgreSQL rows or exposing PII/payloads:
  - Redis ARQ ZSET backlog depth (`ZCARD arq:queue`).
  - TTL-bounded daemon heartbeats (`worker_health:{role}:{instance_id}`) grouped across `dispatcher`, `worker`, and `reaper` (`active_count`, `stale_count`, `age_seconds`), returning HTTP `503 degraded` when Redis is unreachable or a daemon heartbeat is stale beyond `WORKER_HEALTH_STALE_THRESHOLD_SECONDS`.
  - Prometheus-aligned millisecond duration buckets (`50`–`60000` + `+Inf`) and low-cardinality outcome counters (`dispatcher_*`, `worker_*`, `reaper_*`).
- **Docker Compose CLI Probe**: Each daemon container invokes `python -m app.jobs.telemetry --check-role <dispatcher|worker|reaper>` to verify a fresh role heartbeat in Redis.

### 6.2 Tenant-Admin Job Observability (`GET /observability/jobs/summary`)
Protected by `require_role("admin")`, `require_tenant_role("admin")`, and `get_tenant_db` (`FORCE ROW LEVEL SECURITY` on `background_jobs` and `job_attempts`), returning:
- Point-in-time queue depth by status (`PENDING`, `DISPATCHING`, `QUEUED`, `PROCESSING`, `RETRYING`, `COMPLETED`, `FAILED`, `CANCELLED`) and `active_backlog`.
- Windowed (`since_hours`, 1–720) throughput, `success_rate`, `failure_rate`, and `avg_attempts_per_job`.
- PostgreSQL `avg`, `p95` (`percentile_cont(0.95)`), and `max` latency stats (in ms) for `queue_wait_ms`, `dispatch_lag_ms`, and `execution_duration_ms`.
- Per-`job_type` breakdown and sanitized `recent_dlq` entries explicitly omitting encrypted `payload` data and user identifiers.

### 6.3 Phase 7 Integration Hooks
- `WorkerTelemetrySink` protocol (`register_telemetry_sink` / `unregister_telemetry_sink`) emits low-cardinality counter increments, millisecond durations, and structured lifecycle events ready for OpenTelemetry / Sentry / Prometheus wiring.
- `render_prometheus_metrics()` outputs Prometheus text-exposition format (`eduintel_worker_queue_depth`, `eduintel_daemon_active_instances`, `eduintel_*` counters and histogram buckets) with zero high-cardinality labels.

---

## 7. Phase 7 Observability Architecture & Step Progress

In Phase 7 (Observability, Tracing & Performance Optimization), the full observability stack attaches to Phase 6 telemetry hooks without duplicating responsibilities:

### 7.1 Structured Logging, `X-Correlation-ID` & OpenTelemetry Core Tracing (Implemented)
- **Validated Correlation Context & Secret-Redacted JSON Logging (`backend/app/observability/logging.py`):**
  - Every HTTP request passes through `tracing_and_correlation_middleware` in [`backend/app/main.py`](file:///home/dell/projects/eduIntel/backend/app/main.py), validating inbound `X-Correlation-ID` (`^[a-zA-Z0-9._-]{8,64}$`) or generating a fresh 32-hex ID to prevent CRLF/log-forging spoofing, and returning `X-Correlation-ID` + W3C `traceparent` headers.
  - `CorrelationContextFilter` enriches Python `LogRecord` objects with `correlation_id`, active OTel `trace_id`, `span_id`, `service`, and `environment`.
  - `JsonLogFormatter` masks `Bearer` tokens, JWT strings (`eyJ...`), and inline secret/password parameters before emitting structured JSON lines.
- **OpenTelemetry Core, SQLAlchemy & LangGraph Instrumentation (`backend/app/observability/otel.py` & `tracing.py`):**
  - `init_opentelemetry()` uses a reloadable `_ManagedSpanProcessor` with `TraceIdRatioBased` sampling and exports over OTLP gRPC strictly when `OTEL_ENABLED=true` and `OTEL_EXPORTER_OTLP_ENDPOINT` are explicitly set (opening zero network sockets under offline tests).
  - HTTP spans normalize names post-routing to low-cardinality templates (`METHOD /route/{param}`, or `METHOD UNMATCHED` for unknown paths).
  - `instrument_sqlalchemy_engine()` instruments both `backend/app/core/database.py` and daemon `create_daemon_engine()` (`app/jobs/db.py`), stripping string/numeric SQL literals (`'?'` / `?`) and omitting all bind parameters.
  - `@traced_node` wraps LangGraph nodes in `langgraph.node.<name>` child spans while preserving `AgentTraceLog` database state transitions.
- **Zero-Trust Outbox → ARQ Worker Distributed Tracing (`app/jobs/{service,dispatcher,worker,reaper}.py`):**
  - `enqueue_job()` injects non-PII `_telemetry` (`traceparent`, `tracestate`, `correlation_id`) into PostgreSQL job/outbox payloads while `OutboxDispatcher` preserves zero-trust Redis pointers (`{job_id, dispatch_token, dispatch_generation}` only).
  - `process_job_delivery()` restores the parent trace context + `correlation_id` for the execution span (`jobs.execute.<job_type>`), strips `_telemetry` from the payload passed to domain handlers, and bridges worker lifecycle events into OTel span events via `OTelWorkerTelemetrySink`.

### 7.2 Prometheus Metrics Exposition & Cardinality Controls (Implemented — Step 7.2)
- **Metrics Registry & Worker Sink (`backend/app/observability/metrics.py`):**
  - Thread-safe counters, gauges, and cumulative histograms enforcing an explicit `FORBIDDEN_LABEL_KEYS` firewall rejecting `user_id`, `institution_id`, `tenant_id`, `session_id`, `job_id`, `trace_id`, `email`, `prompt`, and `raw_path`.
  - Exports low-cardinality HTTP (`eduintel_http_requests_in_flight`, `eduintel_http_requests_total`, `eduintel_http_request_duration_ms`), live SQLAlchemy pool gauges (`eduintel_db_pool_*`), Redis & `CoordinationMetrics` (`eduintel_redis_*`, `eduintel_coordination_*`), external circuit breaker states (`eduintel_circuit_breaker_*`), AI/LLM request/token/latency/fallback & quota-denial metrics (`eduintel_ai_*`), and merges Redis-backed Phase 6.6 `render_prometheus_metrics()` without duplicate `# TYPE` headers.
  - Registers `PrometheusWorkerSink` (`eduintel_worker_sink_events_total`) on FastAPI and daemon worker/dispatcher/reaper lifecycles.
- **Scrape Security (`GET /metrics`):**
  - Controlled by `PROMETHEUS_METRICS_ENABLED` and optional constant-time Bearer secret `PROMETHEUS_METRICS_TOKEN` (`hmac.compare_digest`), failing closed (`403`) in production if no scrape token is configured, and fail-soft (`eduintel_redis_reachable 0`) when Redis is unreachable.

### 7.3 PII-Scrubbed Sentry Application Error Monitoring (Implemented — Step 7.3)
- **Backend & Daemons (`backend/app/observability/sentry.py`):**
  - Integrates `sentry-sdk[fastapi]` (`FastApiIntegration`, `AsyncioIntegration`, `SqlalchemyIntegration`) strictly fail-soft unless `SENTRY_ENABLED=true` and `SENTRY_DSN` are configured, delegating traces (`traces_sample_rate=0.0`) to OpenTelemetry without duplication.
  - Enforces `send_default_pii=False` and `include_local_variables=False`; recursive `before_send` and `before_breadcrumb` hooks strip auth headers/cookies, sensitive dict keys (`password`, `envelope`, `payload`, `token`, `aadhaar`, `pan`, `email`), stackframe source context (`context_line`, `pre_context`, `post_context`), and reuse `redact_pii()` + `redact_sensitive_log_text()`, tagging every event with `correlation_id` and `trace_id`.
  - `SentryWorkerSink` captures terminal background DLQ failures (`worker.job_finished` with `outcome="failed"`) and sweep crashes (`dispatcher.sweep_error`, `reaper.sweep_error`).
- **React Frontend (`frontend/src/observability/sentry.js`, `components/ErrorBoundary.jsx`, `api/client.js`):**
  - Captures `X-Correlation-ID` response headers on API calls, reports 5xx/network failures and `unhandledrejection` events, wraps the app in `<AppErrorBoundary>` with a clean recovery UI, and scrubs emails/JWTs/Aadhaar/phone patterns + query strings client-side.

### 7.4 PII-Scrubbed Langfuse AI & RAG Observability (Implemented — Step 7.4)
- **Adapter & Exporter Isolation (`backend/app/observability/langfuse.py`):**
  - Wraps `langfuse==3.15.0` behind `LangfuseExporterProtocol` (`SDKLangfuseAdapter` in production, `InMemoryLangfuseExporter` in tests), remaining strictly inert unless `LANGFUSE_ENABLED=true` with explicit keys (`LANGFUSE_PUBLIC_KEY` & `LANGFUSE_SECRET_KEY`).
  - Privacy-first default (`LANGFUSE_LOG_CONTENT=False`): omits raw prompt/output text while capturing `provider`, `model`, `used_fallback` / `fallback_from`, `input_tokens`, `output_tokens`, `latency_ms`, estimated INR cost (`estimate_usage_cost_inr`), `LANGFUSE_PROMPT_VERSION`, active OTel `trace_id`, and `correlation_id`. When `LANGFUSE_LOG_CONTENT=True`, text is double-scrubbed via `sanitize_prompt_for_provider` → `redact_pii` → `redact_sensitive_log_text`.
- **Pipeline Instrumentation:**
  - `LLMProviderRegistry` ([`llm_provider.py`](file:///home/dell/projects/eduIntel/backend/app/core/llm_provider.py)): Emits generation telemetry on success, Gemini→Groq failover, guardrail block, and error paths.
  - `retrieve_and_generate` ([`rag/service.py`](file:///home/dell/projects/eduIntel/backend/app/rag/service.py)): Captures ChromaDB retrieval distance bounds (`min_distance`, `mean_distance`), retrieved chunk counts, `socratic_mode`, `indirect_injection_omitted`, and refusal verdicts.
  - `@traced_node` ([`tracing.py`](file:///home/dell/projects/eduIntel/backend/app/observability/tracing.py)) & `offline_benchmark.py`: Forwards LangGraph node spans and optional benchmark score publishing (`rag.hit_rate_at_3`, `rag.mean_reciprocal_rank`).

### 7.5 Containerized Observability Stack, Alerts & Provisioned Dashboards (Implemented — Step 7.5)
- **Docker Compose `observability` Profile ([`docker-compose.yml`](file:///home/dell/projects/eduIntel/docker-compose.yml)):**
  - Keeps default `docker compose up -d` lightweight while enabling `docker compose --profile observability up -d` to launch `jaeger` (`127.0.0.1:16686`), `otel-collector` (`4317`/`4318`), `prometheus` (`127.0.0.1:9090`), and `grafana` (`127.0.0.1:3001:3000`).
  - All host UI ports strictly bind to `127.0.0.1`, Grafana credentials read `${GRAFANA_ADMIN_USER:-admin}` / `${GRAFANA_ADMIN_PASSWORD:-eduintel_local_dev}` with sign-ups disabled, and persistent `prometheus_data` / `grafana_data` volumes store local telemetry state.
- **OTel Collector & Prometheus Rules (`observability/otel-collector/`, `observability/prometheus/`):**
  - [`observability/otel-collector/config.yaml`](file:///home/dell/projects/eduIntel/observability/otel-collector/config.yaml) ingests OTLP gRPC (`4317`) and HTTP (`4318`) spans through `memory_limiter` + `batch` processors to `jaeger:4317`.
  - [`observability/prometheus/prometheus.yml`](file:///home/dell/projects/eduIntel/observability/prometheus/prometheus.yml) scrapes `backend:8000/metrics` every `15s` and evaluates 8 alert rules in [`observability/prometheus/alerts.yml`](file:///home/dell/projects/eduIntel/observability/prometheus/alerts.yml) (`EduIntelBackendDown`, `EduIntelHighAPIErrorRate`, `EduIntelHighAPILatencyP95`, `EduIntelDBPoolExhaustion`, `EduIntelRedisUnreachable`, `EduIntelWorkerDaemonMissing`, `EduIntelExternalCircuitOpen`, `EduIntelHighAIFallbackRate`).
- **Grafana Auto-Provisioning & 8 Dashboards (`observability/grafana/`):**
  - Auto-provisions Prometheus (`eduintel-prometheus`) and Jaeger (`eduintel-jaeger`) datasources plus 8 JSON dashboards (`01-system-health.json` through `08-error-trends.json`) referencing verified low-cardinality `eduintel_*` metrics and linking RLS-isolated FinOps/job endpoints (`/finops/*`, `/observability/jobs/summary`) for tenant-specific attribution.

### 7.6 Evidence-Driven Performance Optimization & Phase 07 Sign-off (Implemented — Step 7.6)
- **PostgreSQL 16 Composite Index Migration ([`0035_f6a7b8c9d0e1_add_phase_7_6_performance_indexes.py`](file:///home/dell/projects/eduIntel/backend/alembic/versions/0035_f6a7b8c9d0e1_add_phase_7_6_performance_indexes.py)):**
  - Added 9 composite B-Tree indexes aligned with hot multi-tenant analytics and chronological listing filters:
    - `llm_usage_logs`: `(institution_id, created_at)` and `(institution_id, provider, created_at)`
    - `audit_logs`: `(institution_id, created_at)`
    - `agent_trace_logs`: `(institution_id, created_at)` and `(institution_id, trace_id, step_order)`
    - `background_jobs`: `(institution_id, created_at)`
    - `job_attempts`: `(institution_id, started_at)`
    - `study_materials`: `(institution_id, created_at)`
    - `homework_submissions`: `(institution_id, created_at)`
- **Hot Analytics SQL Consolidation ([`observability/service.py`](file:///home/dell/projects/eduIntel/backend/app/observability/service.py)):**
  - Collapsed `_get_gemini_quota_status` (`2 -> 1` query) and `_get_groq_quota_status` (`4 -> 1` query) using conditional window aggregations on `ix_llm_usage_logs_inst_provider_created`, cutting `get_llm_usage_summary` from `8 -> 4` SQL roundtrips.
  - Merged `overview`, `queue_wait_ms`, and `dispatch_lag_ms` in `get_job_observability_summary` into a single conditional pass over `background_jobs`, cutting `get_job_observability_summary` from `8 -> 6` queries.
- **`EXPLAIN (ANALYZE, BUFFERS)` Verification ([`perf_explain_benchmark.py`](file:///home/dell/projects/eduIntel/backend/scripts/perf_explain_benchmark.py), [`perf_benchmark_results.json`](file:///home/dell/projects/eduIntel/backend/app/observability/perf_benchmark_results.json)):**
  - Verified against 1,000 multi-tenant synthetic rows in an isolated PG16 transaction: `Index Scan` selected cleanly across `llm_usage_provider_window` (`0.091 ms`), `llm_usage_summary_window` (`0.141 ms`), `audit_logs_window` (`0.024 ms`), `agent_trace_detail_lookup` (`0.013 ms`), and `background_jobs_window_stats` (`0.215 ms`).
- **Connection Pool & Runaway Query Guardrails ([`database.py`](file:///home/dell/projects/eduIntel/backend/app/core/database.py), [`jobs/db.py`](file:///home/dell/projects/eduIntel/backend/app/jobs/db.py), [`config.py`](file:///home/dell/projects/eduIntel/backend/app/core/config.py)):**
  - Enabled `DB_POOL_USE_LIFO=True` for warm socket reuse, added configurable `DB_STATEMENT_TIMEOUT_MS=30000` (`server_settings` `statement_timeout`) on both API and daemon engines, and exposed env-configurable `JOB_DAEMON_DB_POOL_SIZE=5` / `JOB_DAEMON_DB_MAX_OVERFLOW=5`.
- **Frontend Route Code-Splitting & Vendor Chunking ([`App.jsx`](file:///home/dell/projects/eduIntel/frontend/src/App.jsx), [`vite.config.js`](file:///home/dell/projects/eduIntel/frontend/vite.config.js), [`PageLoader.jsx`](file:///home/dell/projects/eduIntel/frontend/src/components/PageLoader.jsx)):**
  - Kept `/login` eager and converted all remaining 27 route views to `React.lazy()` inside `<Suspense fallback={<PageLoader />}>`, paired with Vite/Rolldown vendor chunks (`vendor-react`, `vendor-sentry`, `vendor-http`).
  - Reduced initial entry JS chunk from **`816.28 kB` (`188.00 kB` gzip)** with a `> 500 kB` warning down to **`50.97 kB` (`13.20 kB` gzip)** (`-93.8%` entry payload) with zero Vite chunk warnings.

---

### 8.4 Alertmanager Routing & Authenticated Production Metrics Scrape (Implemented — Step 8.4)
- **Alertmanager (`prom/alertmanager:v0.27.0` — `docker-compose.yml` `--profile observability`):**
  - Added [`observability/alertmanager/alertmanager.yml`](../../observability/alertmanager/alertmanager.yml) routing `severity="critical"` alerts (`EduIntelBackendDown`, `EduIntelDBPoolExhaustion`, `EduIntelRedisUnreachable`, `EduIntelWorkerDaemonMissing`) to `critical-oncall` (`15s` group wait, `1h` repeat) and `severity="warning"` alerts to `ops-warnings` (`30s` group wait, `4h` repeat).
  - Configured inhibition rules suppressing noisy downstream warnings (`EduIntelHighAPIErrorRate`, `EduIntelHighAPILatencyP95`) while `EduIntelBackendDown` is active and suppressing `EduIntelWorkerDaemonMissing` during `EduIntelRedisUnreachable`.
  - Exposed Alertmanager strictly on `127.0.0.1:9093:9093`.
- **Prometheus Scrape Configurations:**
  - Wired `alerting: alertmanagers: ["alertmanager:9093"]` in [`observability/prometheus/prometheus.yml`](../../observability/prometheus/prometheus.yml).
  - Added [`observability/prometheus/prometheus.prod.yml`](../../observability/prometheus/prometheus.prod.yml) configuring `authorization: { type: Bearer, credentials_file: /etc/prometheus/metrics_bearer_token }` for production `/metrics` scraping (`PROMETHEUS_METRICS_TOKEN`).
- **Incident Response Runbook (Step 8.5):**
  - Authored [`docs/operations/incident-response-runbook.md`](./incident-response-runbook.md) mapping all 8 core rules in `alerts.yml` (`EduIntelBackendDown`, `EduIntelHighAPIErrorRate`, `EduIntelHighAPILatencyP95`, `EduIntelDBPoolExhaustion`, `EduIntelRedisUnreachable`, `EduIntelWorkerDaemonMissing`, `EduIntelExternalCircuitOpen`, `EduIntelHighAIFallbackRate`) to Alertmanager escalation receivers, triage steps, and rollback actions.

---

### 9.1–9.7 WebSocket Lifecycle, Auth, Pub/Sub, AI Stream, Classroom, Exam & Notification Telemetry (Implemented — Steps 9.1–9.7)
- **Low-Cardinality Prometheus Metrics (`backend/app/observability/metrics.py`):**
  - Exports `eduintel_ws_connections_active`, `eduintel_ws_connections_total{outcome}` (including `accepted`, `rejected_origin`, `rejected_unauthorized`, `rejected_forbidden`, `rejected_rate_limit`, `rejected_maintenance`), `eduintel_ws_disconnects_total{reason}`, `eduintel_ws_messages_total{direction,event_type}`, `eduintel_ws_messages_dropped_total{reason}`, `eduintel_ws_heartbeat_timeouts_total`, `eduintel_ws_tickets_total{outcome}` (`issued`, `consumed`, `rejected_invalid`, `unavailable`), `eduintel_ws_pubsub_connected`, `eduintel_ws_pubsub_messages_total{direction,scope}`, `eduintel_ws_pubsub_reconnects_total`, `eduintel_ws_ai_streams_total{outcome}` (`completed`, `truncated`, `blocked`, `cancelled`, `failed`, `rate_limited`, `stream_capped`, `quota_denied`), `eduintel_ws_classroom_events_total{event_type}`, `eduintel_ws_exam_events_total{event_type,outcome}`, and `eduintel_ws_notifications_total{category,outcome}`.
  - Inbound client `event_type` values pass `normalize_ws_event_type_label()`, collapsing unrecognized types to `"other"` so malformed client frames never trigger TSDB cardinality explosions.
- **OpenTelemetry & Correlation Continuity (`backend/app/realtime/router.py`):**
  - Extracts and validates `X-Correlation-ID` on handshake, binds contextvars around the WebSocket receive loop, and emits bounded `ws.connect` and `ws.disconnect` spans without leaving hours-long root spans open.


