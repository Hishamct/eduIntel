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

## 7. Phase 7 Observability Roadmap

In Phase 7 (Observability, Tracing & Performance Optimization), the full observability stack attaches to Phase 6 telemetry hooks without duplicating responsibilities:
1. **OpenTelemetry + Jaeger**: HTTP, DB, LangGraph, and worker span trace context propagation (`X-Correlation-ID` & W3C `traceparent`).
2. **Prometheus & Grafana**: Scrape `/metrics` (via `render_prometheus_metrics()` and app metrics) and provision dashboards for system health, Redis/worker queues, AI fallback rates, and alert rules.
3. **Langfuse & Sentry**: Dedicated AI trace evaluation (Langfuse) and PII-scrubbed exception reporting integrated with `WorkerTelemetrySink` hooks (Sentry).

