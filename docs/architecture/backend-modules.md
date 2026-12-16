# EduIntel AI — Backend Modules Architecture

The EduIntel backend is built as a **Modular Monolith** organized into **18 domain modules** grouped across **four functional tiers**. Each module is packaged inside its own directory within [`backend/app/`](file:///home/dell/projects/eduIntel/backend/app/), adhering to clean architecture principles with separate routers, schemas, models, and domain services.

---

## 1. Module Tier Topology & Dependency Graph

```mermaid
flowchart TD
    subgraph Tier1 ["Tier 1: Shared Modules"]
        Core["core<br><i>Config, DB, Tenant Context, LLM Client</i>"]
        Auth["auth<br><i>JWT, RBAC, Passwords</i>"]
        Users["users<br><i>Profiles, Identity, require_platform_admin</i>"]
        Inst["institutions<br><i>Tenants, Memberships, Onboarding</i>"]
    end

    subgraph Tier2 ["Tier 2: Portal Modules"]
        StudentMod["student<br><i>Homework, Doubts, Materials</i>"]
        TeacherMod["teacher<br><i>Grading, Assignments, Exams</i>"]
        AdminMod["admin<br><i>Timetable, Salary, Fees, Attendance</i>"]
        AnnounceMod["announcements<br><i>System Broadcasts</i>"]
    end

    subgraph Tier3 ["Tier 3: Intelligence Modules"]
        OCRMod["ocr<br><i>Tesseract, PyPDF</i>"]
        RAGMod["rag<br><i>ChromaDB, Gemini Embeddings</i>"]
        MLMod["ml<br><i>XGBoost, SHAP, Worksheets</i>"]
        AgentsMod["agents<br><i>LangGraph Admin & Portal</i>"]
        MCPMod["mcp<br><i>FastMCP Tools Server</i>"]
        ReportsMod["reports<br><i>Parent Narrative Reports</i>"]
    end

    subgraph Tier4 ["Tier 4: Cross-Cutting Modules"]
        GuardMod["guardrails<br><i>PII Masking, Injection Defense</i>"]
        ObsMod["observability<br><i>Token Telemetry, ₹ Cost, Traces</i>"]
        GateMod["gateway<br><i>Reserved External Boundary</i>"]
    end

    %% Dependencies
    Auth --> Core
    Users --> Auth
    Users --> Core
    Inst --> Core
    Inst --> Auth
    Inst --> Users

    StudentMod --> Core
    StudentMod --> Auth
    StudentMod --> Users
    StudentMod --> RAGMod
    StudentMod --> GuardMod

    TeacherMod --> Core
    TeacherMod --> Auth
    TeacherMod --> Users
    TeacherMod --> OCRMod
    TeacherMod --> MLMod

    AdminMod --> Core
    AdminMod --> Auth
    AdminMod --> Users
    AdminMod --> AgentsMod

    AnnounceMod --> Core
    AnnounceMod --> Auth

    OCRMod --> Core
    RAGMod --> Core
    MLMod --> Core
    AgentsMod --> Core
    AgentsMod --> AdminMod
    AgentsMod --> ObsMod
    MCPMod --> Core
    ReportsMod --> Core
    ReportsMod --> MCPMod
    ReportsMod --> GuardMod

    GuardMod --> Core
    ObsMod --> Core
```

---

## 2. Tier 1 — Shared Modules

Shared modules form the foundational layer of the application. They provide identity, access control, database connections, and external API wrappers.

### 2.1. `core` — Foundation & Infrastructure
- **Directory**: [`backend/app/core/`](file:///home/dell/projects/eduIntel/backend/app/core/)
- **Key Files**:
  - `config.py`: `Settings` class using `pydantic-settings` to parse environment variables (`DATABASE_URL`, `REDIS_URL`, `WORKER_*`, `CIRCUIT_BREAKER_*`, `GEMINI_API_KEY`, `GROQ_API_KEY`, etc.).
  - `database.py`: Asynchronous engine creation (`create_async_engine`), `AsyncSession` factory (`async_sessionmaker`), and the FastAPI dependency `get_db()`.
  - `redis.py`: Centralized `RedisManager` with bounded connection pooling, throttled fail-soft recovery, credential masking (`mask_redis_url`), and tenant/global key builders (`build_redis_key`, `build_global_redis_key`).
  - `rate_limiter.py`: `DistributedRateLimiter` sliding-window limiter backed by Redis ZSETs with fail-soft fallback.
  - `coordination.py`: `DistributedCoordinationLock` and label-free `CoordinationMetrics` snapshots.
  - `resilience.py`: Error classification (`QUOTA_EXHAUSTED`, `TRANSIENT`, `PERMANENT`), jittered exponential backoff, and 3-state circuit breakers (`gemini_llm`, `groq_llm`, `gemini_embeddings`, `smtp_delivery`).
  - `tenant.py`: Multi-tenant context extraction (`get_tenant_context`), institutional role validation (`require_tenant_role`), transaction-local tenant DB session (`get_tenant_db`), and privileged platform admin DB session (`get_platform_admin_db`).
  - `models.py`: Declarative Base and `TimestampMixin` (`id`, `created_at`, `updated_at`).
  - `llm_client.py` & `llm_provider.py`: Centralized circuit-protected LLM inference wrapper managing primary Google Gemini with automatic fallback to Groq. Emits `LLMCallUsage` metrics.

### 2.2. `auth` — Authentication & Identity
- **Directory**: [`backend/app/auth/`](file:///home/dell/projects/eduIntel/backend/app/auth/)
- **Key Files**:
  - `router.py`: Handles `/auth/signup` (disabled, SEC-02), `/auth/login` (HttpOnly cookie, SEC-10), `/auth/logout`, `/auth/password-reset/request`, `/auth/password-reset/confirm`.
  - `security.py`: Password hashing with bcrypt, JWT access token generation and decoding utilities.
  - `service.py`: User registration validation, password authentication logic, SHA-256 token hashing, and SMTP invitation dispatch.
  - `models.py`: `User` model with `email`, `hashed_password`, `role`, `is_active`, `is_platform_admin`.
  - `schemas.py`: Pydantic models for login, password reset, and token response.

### 2.3. `users` — Profiles & Access Dependencies
- **Directory**: [`backend/app/users/`](file:///home/dell/projects/eduIntel/backend/app/users/)
- **Key Files**:
  - `dependencies.py`: Core FastAPI security dependencies: `get_current_user` (JWT validation), `require_role`, and `require_platform_admin` (direct database check).
  - `router.py`: Endpoints for `/api/users/me` and role-specific profile updates.
  - `models.py`: `StudentProfile` (grade, roll_number, parent_email), `TeacherProfile` (department, designation), and `AdminProfile`.
  - `schemas.py`: Profile view and edit schemas.

### 2.4. `institutions` — Multi-Tenancy & Platform Administration
- **Directory**: [`backend/app/institutions/`](file:///home/dell/projects/eduIntel/backend/app/institutions/)
- **Key Files**:
  - `router.py`: Platform Admin institution listing with live aggregates (`GET /institutions`), atomic onboarding (`POST /institutions`), caller memberships (`GET /institutions/me`), active tenant context (`GET /institutions/current`), institution detail (`GET /institutions/{id}`), and operational status updates (`PATCH /institutions/{id}/status`).
  - `models.py`: `Institution` (slug, contact_email, is_active) and `InstitutionMembership` (user_id, institution_id, role, status).
  - `schemas.py`: Input/output Pydantic schemas validating `EmailStr` (SEC-01), accurate delivery reporting (SEC-04), and status updates.

---

## 3. Tier 2 — Portal Modules

Portal modules deliver domain logic tailored directly to the primary user roles of the application.

### 3.1. `student` — Student Portal & Homework
- **Directory**: [`backend/app/student/`](file:///home/dell/projects/eduIntel/backend/app/student/)
- **Key Files**:
  - `router.py`: Homework submission endpoints, doubt forum conversation thread creation, study material downloads, and dashboard statistics.
  - `models.py`: `HomeworkSubmission` (file path, status, marks, feedback) and `DoubtThread` / `DoubtMessage`.
  - `service.py`: Orchestrates homework uploads and dispatches doubt queries to the Socratic RAG pipeline.

### 3.2. `teacher` — Teacher Portal & Grading
- **Directory**: [`backend/app/teacher/`](file:///home/dell/projects/eduIntel/backend/app/teacher/)
- **Key Files**:
  - `router.py`: Assignment creation, homework grading with OCR text inspection, exam score entry, and flagged student reviews.
  - `models.py`: `Assignment` and `ExamResult`.
  - `service.py`: Computes assignment statistics, grades submissions, and links OCR text to submissions.

### 3.3. `admin` — Administrative Management
- **Directory**: [`backend/app/admin/`](file:///home/dell/projects/eduIntel/backend/app/admin/)
- **Key Files**:
  - `router.py`: Weekly timetable scheduling, teacher payroll/salary records, student fee installments, and attendance logging.
  - `models.py`: `TimetableEntry`, `SalaryRecord`, `FeeRecord`, and `AttendanceRecord`.
  - `service.py`: Business logic for financial calculations, overdue fee aggregations, and attendance rate percentages.

### 3.4. `announcements` — System-Wide Broadcasts
- **Directory**: [`backend/app/announcements/`](file:///home/dell/projects/eduIntel/backend/app/announcements/)
- **Key Files**:
  - `router.py`: CRUD endpoints for system announcements targeted to students, teachers, or all users.
  - `models.py`: `Announcement` model (`title`, `content`, `target_role`, `is_active`).

---

## 4. Tier 3 — Intelligence & AI Modules

These modules encapsulate document parsing, machine learning inference, vector retrieval, and agentic workflows.

### 4.1. `ocr` — Optical Character Recognition
- **Directory**: [`backend/app/ocr/`](file:///home/dell/projects/eduIntel/backend/app/ocr/)
- **Key Files**:
  - `service.py`: Image pre-processing (grayscale conversion, thresholding, noise reduction) using Pillow, text extraction via PyTesseract, and digital PDF text parsing via PyPDF.
  - `router.py`: Endpoint `/api/ocr/extract` for ad-hoc OCR extraction and confidence scoring.

### 4.2. `rag` — Vector Retrieval & Socratic Answering
- **Directory**: [`backend/app/rag/`](file:///home/dell/projects/eduIntel/backend/app/rag/)
- **Key Files**:
  - `service.py`: Manages two persistent ChromaDB collections (`portal_help_docs` and `study_materials`). Computes document embeddings using Google Gemini (`gemini-embedding-001`), executes semantic similarity search, and constructs prompt context.
  - `router.py`: Endpoints for document ingestion, search query testing, and RAG-augmented QA.

### 4.3. `ml` — Predictive Diagnostics & Explainability
- **Directory**: [`backend/app/ml/`](file:///home/dell/projects/eduIntel/backend/app/ml/)
- **Key Files**:
  - `diagnosis.py`: Real-time student at-risk prediction inference using `models/at_risk_model.joblib`.
  - `explain.py`: SHAP TreeExplainer calculating top feature impacts for diagnosed students.
  - `recommendations.py`: Weak topic prediction using `models/weak_topic_model.joblib`.
  - `worksheet_generator.py`: Generates targeted practice worksheets for predicted weak topics.
  - `train_at_risk_model.py` & `train_weak_topic_model.py`: Training pipelines tracking metrics to MLflow (`mlflow.db`).
  - `router.py`: Endpoints `/api/ml/diagnose/{student_id}`, `/api/ml/weak-topics/{student_id}`, and `/api/ml/worksheet/generate`.

### 4.4. `agents` — LangGraph AI Assistants
- **Directory**: [`backend/app/agents/`](file:///home/dell/projects/eduIntel/backend/app/agents/)
- **Key Files**:
  - `admin_assistant.py`: Stateful LangGraph state machine orchestrating 6 safe, parameterized administrative reporting tools (contained during Phase 0A). Disallows raw SQL execution.
  - `portal_assistant.py`: LangGraph conversational agent guiding users through EduIntel navigation and documentation using RAG.
  - `router.py`: Assistant chat endpoints `/api/admin/assistant/query` and `/api/portal/assistant/query`.

### 4.5. `mcp` — Model Context Protocol Server
- **Directory**: [`backend/app/mcp/`](file:///home/dell/projects/eduIntel/backend/app/mcp/)
- **Key Files**:
  - `server.py`: FastMCP server exposing database query and messaging tools (`get_student_data`, `send_email`) over stdio protocol.

### 4.6. `reports` — Automated Parent Reporting
- **Directory**: [`backend/app/reports/`](file:///home/dell/projects/eduIntel/backend/app/reports/)
- **Key Files**:
  - `parent_report_agent.py`: Aggregates academic grades, attendance percentages, and homework metrics; invokes LLM to draft a personalized narrative; redacts PII; and dispatches via SMTP.
  - `router.py`: Trigger endpoint `/api/reports/parent-report/{student_id}`.

---

## 5. Tier 4 — Cross-Cutting & Observability Modules

### 5.1. `guardrails` — Security & Safety Layer
- **Directory**: [`backend/app/guardrails/`](file:///home/dell/projects/eduIntel/backend/app/guardrails/)
- **Key Files**:
  - `pii_redaction.py`: High-performance regex engine that masks sensitive PII (Aadhaar numbers, Indian mobile numbers, emails, IPv4/v6, credit card numbers).
  - `prompt_injection.py`: Heuristic scanner detecting jailbreak attempts, role-play overrides, and system prompt tampering.
  - `anti_cheating.py`: Educational guardrail intercepting direct answer queries and enforcing Socratic pedagogical redirection.

### 5.2. `observability` — Telemetry, Tracing, Logging & FinOps
- **Directory**: [`backend/app/observability/`](file:///home/dell/projects/eduIntel/backend/app/observability/)
- **Key Files**:
  - `logging.py`: Phase 7.1 validated `X-Correlation-ID` contextvars, `CorrelationContextFilter` (injecting `trace_id`/`span_id`), secret/JWT redaction, and `JsonLogFormatter` / `TextContextFormatter`.
  - `langfuse.py`: Phase 7.4 PII-scrubbed AI & RAG observability (`InMemoryLangfuseExporter` / `SDKLangfuseAdapter`, `record_llm_generation`, `record_rag_retrieval`, `record_agent_node_span`, `record_eval_score`) linking LLM fallbacks, RAG distances, and INR cost estimates cleanly to OTel `trace_id`s.
  - `metrics.py`: Phase 7.2 thread-safe low-cardinality Prometheus 0.0.4 registry (`eduintel_http_*`, `eduintel_db_pool_*`, `eduintel_redis_*`, `eduintel_coordination_*`, `eduintel_circuit_breaker_*`, `eduintel_ai_*`) and `PrometheusWorkerSink`.
  - `otel.py`: Phase 7.1 OpenTelemetry `TracerProvider` lifecycle, W3C `TraceContextTextMapPropagator`, literal-stripped SQLAlchemy cursor span instrumentation, and `OTelWorkerTelemetrySink` (`WorkerTelemetrySink` bridge).
  - `sentry.py`: Phase 7.3 PII-scrubbed Sentry SDK error monitoring across FastAPI and background daemons (`SentryWorkerSink`), reusing guardrail PII redaction and log secret masking.
  - `router.py`: Exposes admin-only `GET /observability/llm-usage-summary`, `GET /observability/agent-traces/summary`, `GET /observability/agent-traces/{trace_id}`, and `GET /observability/jobs/summary`.
  - `service.py`: Computes consolidated single-pass LLM token usage summaries (`8 -> 4` SQL queries), agent trace summaries, and tenant-scoped background job latency percentiles, throughput, and sanitized DLQ metrics (`get_job_observability_summary`, `8 -> 6` SQL queries).
  - `perf_benchmark_results.json`: Baseline PG16 `EXPLAIN (ANALYZE, BUFFERS)` query execution snapshot generated via `backend/scripts/perf_explain_benchmark.py`.
  - `schemas.py`: Response models (`JobObservabilitySummaryResponse`) enforcing sanitized field projection.
  - `tracing.py`: Decorates LangGraph agent nodes (`traced_node`) with both `agent_trace_logs` step state and OpenTelemetry child spans (`langgraph.node.<name>`).
  - `models.py` & `quota/`: SQLAlchemy models and dual-ledger FinOps engine (`MeteredAIService`, `QuotaReconciliationSweeper`).

### 5.3. `jobs` — Transactional Outbox & Background Workers (Phase 6)
- **Directory**: [`backend/app/jobs/`](file:///home/dell/projects/eduIntel/backend/app/jobs/)
- **Key Files**:
  - `models.py` & `service.py`: `BackgroundJob`, `JobOutbox`, `JobAttempt`, `enqueue_job`, and concurrency-safe cancellation (`cancel_job`).
  - `dispatcher.py`: `OutboxDispatcher` running under `eduintel_dispatcher`, polling `fn_claim_outbox_batch`, enqueuing zero-trust ARQ pointers, and acknowledging via `fn_acknowledge_outbox_batch`.
  - `worker.py`: ARQ `WorkerSettings` & `process_job_delivery` running under `eduintel_worker`, claiming jobs via `fn_resolve_and_claim_job`, extending execution leases, and handling retries/DLQ.
  - `reaper.py`: `JobReaper` running under `eduintel_reaper`, recovering stalled `PROCESSING` leases and lost `QUEUED` jobs with fail-soft Redis telemetry.
  - `telemetry.py`: `WorkerMetricsRegistry`, TTL-bounded daemon heartbeats, ARQ queue depth inspection, Prometheus text renderer, `WorkerTelemetrySink` hooks for Phase 07, and CLI `--check-role` probe.
  - `crypto.py` & `email.py`: HKDF + AES-256-GCM encrypted email envelopes with post-delivery payload scrubbing.
  - `router.py`: Tenant-scoped `GET /jobs/{job_id}` and `POST /jobs/{job_id}/cancel`.

### 5.4. `realtime`, `exams` & `notifications` — Real-Time WebSockets, Live Assessments & Notifications (Phase 9 Steps 9.1–9.8)
- **Directories**: [`backend/app/realtime/`](file:///home/dell/projects/eduIntel/backend/app/realtime/), [`backend/app/exams/`](file:///home/dell/projects/eduIntel/backend/app/exams/), and [`backend/app/notifications/`](file:///home/dell/projects/eduIntel/backend/app/notifications/)
- **Key Files**:
  - `notifications/models.py`, `schemas.py`, `service.py`, `router.py`: `Notification` ORM (`FORCE ROW LEVEL SECURITY` in Migration `0037`), idempotent fan-out helpers (`create_user_notifications`, `resolve_section_student_ids`, `resolve_institution_user_ids`), post-commit `dispatch_notifications_fail_soft`, multi-tab read sync (`sync_read_state_fail_soft`), and `/notifications/*` REST APIs.
  - `realtime/notifications.py`: `WSNotificationCoordinator` handling inbound `notification.mark_read` & `notification.mark_all_read` frames inside short-lived tenant-RLS sessions and syncing all open tabs of `(institution_id, user_id)`.
  - `exams/models.py`, `schemas.py`, `service.py`, `router.py`: `LiveExam`, `LiveExamQuestion`, `LiveExamSubmission` (`FORCE ROW LEVEL SECURITY` in Migration `0036`), `Timetable` / `StudentProfile` section RBAC, `clock_timestamp()` deadline enforcement, `ON CONFLICT DO NOTHING` duplicate/idempotent submission fencing, and `POST /exams/{id}/submit` HTTP fallback.
  - `realtime/exams.py`: `ExamRealtimeCoordinator` handling WS `exam.submit`, `exam.sync` reconnect recovery, room broadcasts (`exam.started`, `exam.question`, `exam.progress`, `exam.ended`), and Redis-deduped `exam.tick` countdown loops drained cleanly on app shutdown.
  - `realtime/schemas.py`: Versioned JSON envelope (`WSEnvelope`, `WSInboundEnvelope`, `WSAIQueryPayload`, `WSAICancelPayload`, `WSClassroomJoinPayload`, `WSClassroomLeavePayload`, `WSClassroomAnnouncePayload`, `WSExamSubmitPayload`, `WSExamSyncPayload`, `WSNotificationMarkReadPayload`, `WSNotificationMarkAllReadPayload`), `WSCloseCode`, pre-decode byte caps (`WS_MAX_MESSAGE_BYTES`), and `parse_inbound_frame()`.
  - `auth.py`: Single-use SHA-256 WS ticket store (`GETDEL`), CSWSH Origin validation, short-lived DB active-membership verification, and per-message RBAC (`authorize_inbound_event`).
  - `ai_stream.py`: `WSAssistantCoordinator` executing decoupled student Portal Assistant streams (`ai.prompt`/`ai.cancel`) with `StreamingValidationBuffer` lookahead holdback, Redis 10-stream caps, `MeteredRequestContext`, and quiescent lease release.
  - `classroom.py`: `ClassroomService` verifying `StudentProfile` / `Timetable` membership inside short-lived tenant-RLS sessions and dispatching `classroom.joined` / `classroom.left` / `classroom.roster` / `classroom.announcement`.
  - `pubsub.py`: Dedicated non-timeout Redis Pub/Sub relay (`RedisPubSubRelay`), channel-to-tenant verification (`user`, `institution`, `room`, `broadcast`, `control`), OTel context propagation, and standalone `publish_user_event`/`publish_institution_event`/`publish_room_event` helpers for ARQ workers.
  - `presence.py`: TTL-bounded Redis ZSET + Lua cluster-wide presence & classroom room roster trackers (`RedisPresenceTracker`, `RedisRoomRosterTracker`) using chunked `100`-command Redis Lua pipelines (`_execute_pipelined_eval_batch`) for heartbeat renewals.
  - `connection.py`: `ManagedConnection` single-writer coroutine + bounded `asyncio.Queue` with idempotent slow-consumer eviction latching (`claim_slow_consumer_eviction`) and `1008` disconnection.
  - `manager.py`: `WebSocketManager` singleton tracking per-worker, per-room, and cluster-wide caps, atomic frame-0 `system.welcome` queueing, bounded concurrent stale teardown (`asyncio.Semaphore(32)`), Redis presence/room renewal, cross-worker revocation, and `1001` graceful shutdown draining.
  - `router.py`: `POST /ws/ticket`, fail-closed `WS /ws`, and `GET /health/ws`.

### 5.5. `gateway` — External Boundary
- **Directory**: [`backend/app/gateway/`](file:///home/dell/projects/eduIntel/backend/app/gateway/)
- **Status**: Reserved boundary for external API rate limiting, webhook receivers, or third-party LMS integrations.

