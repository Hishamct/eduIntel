# EduIntel AI — API Route Inventory

This inventory documents **88 endpoints** across the routers mounted in the FastAPI application ([`backend/app/main.py`](file:///home/dell/projects/eduIntel/backend/app/main.py)) on branch `develop/production-readiness`.

---

## 📑 Router Summary Index

| Router Tag | Prefix | Endpoint Count | Role Requirement |
|---|---|:---:|---|
| **Health & Core** | `/` | 4 | Public |
| **Authentication** | `/api/auth` | 4 | Public |
| **Institutions & Tenants** | `/institutions` | 6 | Authenticated / Platform Admin |
| **Users & Profiles** | `/api/users` | 3 | Authenticated / Specific Roles |
| **Student Portal** | `/api/student` | 8 | `student` (Tenant Scoped) |
| **Teacher Portal** | `/api/teacher` | 8 | `teacher` (Tenant Scoped) |
| **Admin Portal** | `/api/admin` | 13 | `admin` (Tenant Scoped) |
| **Announcements** | `/api/announcements`| 4 | Authenticated (`admin` for write) |
| **OCR Processing** | `/api/ocr` | 2 | Authenticated (`teacher`/`student`) |
| **RAG & Vectors** | `/api/rag` | 4 | Authenticated (Tenant Scoped) |
| **Machine Learning**| `/api/ml` | 4 | Authenticated (`teacher`/`admin`) |
| **AI Agents & Sessions** | `/agents`, `/api/portal/assistant` | 5 | `admin` / Authenticated (Tenant Scoped) |
| **Parent Reports** | `/reports` | 2 | `admin` / `teacher` (Tenant Scoped) |
| **Background Jobs** | `/jobs` | 2 | Authenticated (Tenant / Owner / Role Scoped) |
| **Observability** | `/observability`| 4 | `admin` (Tenant Scoped) |
| **Tenant FinOps** | `/finops` | 5 | `admin` (Tenant Scoped) |
| **Platform Admin FinOps** | `/platform-admin/finops` | 10 | Platform Admin |
| **Total** | | **88** | |

---

## 1. Health & System Endpoints

| Method | Path | Auth / Role | Description | Request Body | Response |
|---|---|:---:|---|---|---|
| `GET` | `/` | Public | System root check | None | `{"status": "ok", "app": "EduIntel AI"}` |
| `GET` | `/health` | Public | System health status & maintenance gate | None | `{"status": "ok", "maintenance": bool}` |
| `GET` | `/health/redis` | Public | Redis ping, pool metrics, coordination & circuit-breaker snapshots (`200`/`503`) | None | JSON health object |
| `GET` | `/health/workers` | Public | Global Redis daemon heartbeats (`dispatcher`, `worker`, `reaper`), ARQ queue depth & metrics (`?require_daemons=true`, `200`/`503`) | None | JSON worker probe |

---

## 2. Authentication Router (`/auth`)

| Method | Path | Auth / Role | Description | Request Body | Response |
|---|---|:---:|---|---|---|
| `POST` | `/auth/signup` | **Disabled** | Public self-registration disabled (SEC-02) | None | `403 Forbidden` |
| `POST` | `/auth/login` | Public | Authenticate user, set `HttpOnly` cookie & return JWT (SEC-10) | `LoginRequest` (email, password) | `200 OK` (`TokenResponse` + Cookie) |
| `POST` | `/auth/logout` | Public | Clear `HttpOnly` authentication cookie (SEC-10) | None | `200 OK` (`{"message": "Successfully logged out"}`) |
| `POST` | `/auth/password-reset/request` | Public (Rate Limited) | Request reset link (5 req/min, background SMTP, SEC-01) | `PasswordResetRequest` (email) | `200 OK` (`{"message": "..."}`) |
| `POST` | `/auth/password-reset/confirm` | Public | Reset password using SHA-256 verified token (SEC-01) | `PasswordResetConfirm` (token, new_pw)| `200 OK` (`{"message": "..."}`) |

---

## 3. Institutions & Multi-Tenancy Router (`/institutions`)

| Method | Path | Auth / Role | Description | Request Body | Response |
|---|---|:---:|---|---|---|
| `GET` | `/institutions` | `platform_admin` | List all institutions with aggregated student, teacher, and admin counts (via `get_platform_admin_db`) | None | `200 OK` (`List[InstitutionListItemResponse]`) |
| `POST` | `/institutions` | `platform_admin` | Atomically provision institution, initial inactive admin, membership, and 48h activation token | `InstitutionOnboardRequest` (`name`, `slug`, `admin_email`, `admin_name`, `contact_email`) | `201 Created` (`InstitutionOnboardResponse`) |
| `GET` | `/institutions/me` | Authenticated | Retrieve all active institution memberships for current user | None | `200 OK` (`List[UserInstitutionMembershipResponse]`) |
| `GET` | `/institutions/current` | Authenticated | Retrieve active tenant institution details resolved from request context | None | `200 OK` (`InstitutionResponse`) |
| `GET` | `/institutions/{institution_id}` | `platform_admin` | Retrieve detailed metrics and membership breakdown for specific institution | None | `200 OK` (`InstitutionListItemResponse`) |
| `PATCH` | `/institutions/{institution_id}/status` | `platform_admin` | Update institution operational status (active / suspended) with reason | `InstitutionStatusUpdate` (`is_active`, `reason`) | `200 OK` (`InstitutionResponse`) |

---

## 4. Users Router (`/api/users`)

| Method | Path | Auth / Role | Description | Request Body | Response |
|---|---|:---:|---|---|---|
| `GET` | `/api/users/me` | Authenticated | Retrieve current user profile | None | `200 OK` (`UserProfileResponse`) |
| `PUT` | `/api/users/me` | Authenticated | Update current user details | `UserUpdateRequest` | `200 OK` (`UserProfileResponse`) |
| `GET` | `/api/users/{user_id}` | `admin` | Retrieve specific user by ID | None | `200 OK` (`UserAdminViewResponse`) |

---

## 4. Student Portal Router (`/api/student`)

| Method | Path | Auth / Role | Description | Request Body / Params | Response |
|---|---|:---:|---|---|---|
| `GET` | `/api/student/dashboard` | `student` | Aggregate dashboard metrics | None | `200 OK` (`StudentDashboardSummary`) |
| `GET` | `/api/student/homework` | `student` | List student's assignments & submissions | `?status=pending/submitted` | `200 OK` (`List[HomeworkItem]`) |
| `POST` | `/api/student/homework` | `student` | Submit homework file | Multipart (`assignment_id`, `file`) | `201 Created` (`SubmissionResponse`) |
| `GET` | `/api/student/doubts` | `student` | List student doubt threads | `?subject=Physics` | `200 OK` (`List[DoubtThreadSummary]`) |
| `POST` | `/api/student/doubts` | `student` | Open new doubt thread | `DoubtCreate` (title, subject, question) | `201 Created` (`DoubtThreadDetail`) |
| `POST` | `/api/student/doubts/{id}/messages`| `student` | Post message & get Socratic AI reply | `MessageCreate` (content) | `200 OK` (`DoubtMessagePair`) |
| `GET` | `/api/student/materials`| `student` | List study notes and PDFs | `?subject=Math` | `200 OK` (`List[StudyMaterialItem]`) |
| `GET` | `/api/student/attendance`| `student` | View personal attendance record | `?month=10&year=2026` | `200 OK` (`AttendanceHistory`) |

---

## 5. Teacher Portal Router (`/api/teacher`)

| Method | Path | Auth / Role | Description | Request Body / Params | Response |
|---|---|:---:|---|---|---|
| `GET` | `/api/teacher/dashboard` | `teacher` | Teacher dashboard stats | None | `200 OK` (`TeacherDashboardSummary`) |
| `GET` | `/api/teacher/assignments` | `teacher` | List teacher's assignments | None | `200 OK` (`List[AssignmentItem]`) |
| `POST` | `/api/teacher/assignments` | `teacher` | Create new assignment | `AssignmentCreate` (title, due_date, max_marks)| `201 Created` (`AssignmentResponse`) |
| `GET` | `/api/teacher/grading` | `teacher` | List pending submissions to grade | `?assignment_id=uuid` | `200 OK` (`List[GradingItem]`) |
| `POST` | `/api/teacher/grading/{submission_id}`| `teacher`| Submit grade and feedback | `GradeSubmissionRequest` (marks, feedback)| `200 OK` (`GradedSubmissionResponse`) |
| `GET` | `/api/teacher/materials` | `teacher` | List uploaded study notes | None | `200 OK` (`List[StudyMaterialItem]`) |
| `POST` | `/api/teacher/materials` | `teacher` | Upload & index new material | Multipart (`title`, `subject`, `file`) | `201 Created` (`MaterialResponse`) |
| `POST` | `/api/teacher/exams` | `teacher` | Record student exam scores | `ExamScoreBatchCreate` | `201 Created` (`ExamBatchResponse`) |

---

## 6. Admin Portal Router (`/api/admin`)

| Method | Path | Auth / Role | Description | Request Body / Params | Response |
|---|---|:---:|---|---|---|
| `GET` | `/api/admin/dashboard` | `admin` | Overall institute KPI metrics | None | `200 OK` (`AdminDashboardKPIs`) |
| `GET` | `/api/admin/timetable` | `admin` | List weekly timetable entries | `?day=Monday&teacher_id=uuid` | `200 OK` (`List[TimetableItem]`) |
| `POST` | `/api/admin/timetable` | `admin` | Create timetable schedule | `TimetableCreate` | `201 Created` (`TimetableItem`) |
| `DELETE`| `/api/admin/timetable/{id}`| `admin`| Remove timetable entry | None | `204 No Content` |
| `GET` | `/api/admin/salary` | `admin` | List teacher payroll records | `?month=10&year=2026` | `200 OK` (`List[SalaryItem]`) |
| `POST` | `/api/admin/salary` | `admin` | Record teacher salary disbursement | `SalaryCreate` (teacher_id, base, bonus)| `201 Created` (`SalaryItem`) |
| `GET` | `/api/admin/fees` | `admin` | List student fee records | `?status=pending/overdue` | `200 OK` (`List[FeeItem]`) |
| `POST` | `/api/admin/fees` | `admin` | Create or update fee installment | `FeeRecordCreate` | `201 Created` (`FeeItem`) |
| `POST` | `/api/admin/attendance` | `admin` | Record daily attendance roster | `AttendanceBatchCreate` | `201 Created` (`BatchAttendanceResponse`) |
| `POST` | `/admin/teachers` | `admin` | Provision new teacher account (SEC-02) | `AdminTeacherCreate` (email, password, name, department) | `201 Created` (`TeacherProfileOut`) |
| `POST` | `/admin/students` | `admin` | Provision new student account (SEC-02) | `AdminStudentCreate` (email, password, name, grade, section) | `201 Created` (`StudentProfileOut`) |
| `POST` | `/admin/administrators` | `admin` | Provision additional administrator (SEC-02) | `AdminCreate` (email, password, name) | `201 Created` (`AdminProfileOut`) |
| `POST` | `/api/admin/assistant/query`| `admin`| LangGraph Admin Assistant QA | `AgentQueryRequest` (prompt) | `200 OK` (`AgentQueryResponse`) |

---

## 7. Announcements Router (`/api/announcements`)

| Method | Path | Auth / Role | Description | Request Body | Response |
|---|---|:---:|---|---|---|
| `GET` | `/api/announcements` | Authenticated | List visible announcements | `?target_role=student/teacher/all` | `200 OK` (`List[AnnouncementItem]`) |
| `POST` | `/api/announcements` | `admin` | Create new announcement | `AnnouncementCreate` | `201 Created` (`AnnouncementItem`) |
| `PUT` | `/api/announcements/{id}`| `admin` | Update announcement | `AnnouncementUpdate` | `200 OK` (`AnnouncementItem`) |
| `DELETE`| `/api/announcements/{id}`| `admin` | Archive/delete announcement| None | `204 No Content` |

---

## 8. OCR Processing Router (`/ocr`)

| Method | Path | Auth / Role | Description | Request Body | Response |
|---|---|:---:|---|---|---|
| `POST` | `/ocr/extract` | Authenticated | Extract text (5 MB limit, magic bytes, concurrency semaphore, SEC-05) | Multipart (`file`, `clean_text=true`) | `200 OK` (`OCRExtractResult`) |
| `GET` | `/ocr/status/{task_id}`| Authenticated | Get OCR extraction status | None | `200 OK` (`OCRStatusResponse`) |

---

## 9. RAG & Vector Router (`/rag`)

| Method | Path | Auth / Role | Description | Request Body | Response |
|---|---|:---:|---|---|---|
| `POST` | `/rag/ingest` | `teacher`/`admin` | Ingest chunks tagged with `institution_id` (SEC-08) | `RAGIngestRequest` (collection, text) | `201 Created` (`IngestResult`) |
| `POST` | `/rag/query` | Authenticated | Search vector collection with mandatory tenant filter (SEC-08) | `RAGQueryRequest` (query, collection, top_k) | `200 OK` (`RAGQueryResult`) |
| `GET` | `/rag/recommendations/{student_id}` | Authenticated | Topic recommendations with tenant isolation (SEC-08) | None | `200 OK` (`List[RAGChunk]`) |
| `GET` | `/rag/debug-query` | `admin` | Debug retrieval with tenant filter (SEC-08) | `?query=...` | `200 OK` (`DebugQueryResult`) |
| `GET` | `/rag/collections` | `admin` | List active ChromaDB collections | None | `200 OK` (`List[CollectionInfo]`) |
| `DELETE`| `/rag/documents/{doc_id}`| `admin` | Remove document from vector index | None | `204 No Content` |

---

## 10. Machine Learning Router (`/ml`)

| Method | Path | Auth / Role | Description | Request Body | Response |
|---|---|:---:|---|---|---|
| `GET` | `/ml/diagnose/{student_id}` | `teacher`/`admin` | At-risk prediction & SHAP factors (timetable section check, SEC-07) | None | `200 OK` (`RiskDiagnosisResponse`) |
| `GET` | `/ml/predict/at-risk/{student_id}` | `teacher`/`admin` | Binary risk prediction (timetable section check, SEC-07) | None | `200 OK` (`RiskPredictionResponse`) |
| `GET` | `/ml/predict/weak-topics/{student_id}`| `teacher`/`admin` | Predict weak topics (timetable section check, SEC-07) | None | `200 OK` (`WeakTopicsResponse`) |
| `GET` | `/ml/explain/at-risk/{student_id}` | `teacher`/`admin` | SHAP explanation breakdown (timetable section check, SEC-07) | None | `200 OK` (`SHAPExplanationResponse`) |
| `GET` | `/ml/recommend-topic` | `teacher`/`admin` | Pedagogical recommendations for weak topic | `?subject=...&topic=...` | `200 OK` (`TopicRecommendation`) |
| `POST` | `/ml/worksheet/generate` | `teacher` | Generate targeted practice questions | `WorksheetGenerateRequest` (student_id, topic)| `200 OK` (`WorksheetResponse`) |
| `POST` | `/ml/retrain` | `admin` | Trigger offline XGBoost retraining | `RetrainParams` | `202 Accepted` (`RetrainJobStatus`) |

---

## 11. AI Agents & Help Router

| Method | Path | Auth / Role | Description | Request Body | Response |
|---|---|:---:|---|---|---|
| `POST` | `/portal/assistant/query` | Authenticated | Chat with Portal Help Assistant (token streaming, guardrails) | `HelpQueryRequest` (message) | `200 OK` (`HelpQueryResponse`) |
| `POST` | `/agents/portal-assistant/chat/stream` | Authenticated (Rate Limited & Stream Capped) | HTTP SSE streaming Portal Assistant with Redis `InstitutionalStreamManager` (max 10/tenant) & `StreamingValidationBuffer` | `PortalAssistantRequest` | `text/event-stream` (`200 OK`) |
| `GET` | `/portal/assistant/sessions` | Authenticated | List user's conversation sessions | None | `200 OK` (`List[SessionSummary]`) |
| `DELETE` | `/portal/assistant/sessions/{session_id}` | Authenticated | Soft-delete conversation session | None | `200 OK` (`{"status": "deleted"}`) |
| `POST` | `/agents/admin-assistant/chat` | `admin` | LangGraph Admin Assistant (tenant isolation, aggregation guard, SEC-09) | `AdminAssistantChatRequest` | `200 OK` (`AdminAssistantChatResponse`) |

---

## 12. Parent Reporting & Background Jobs Routers (`/reports` & `/jobs`)

| Method | Path | Auth / Role | Description | Request Body | Response |
|---|---|:---:|---|---|---|
| `POST` | `/reports/parent-report/{student_id}`| `admin`/`teacher` | Async queue (`202 Accepted` default) or `?sync=true` parent report generation & encrypted email dispatch (SEC-03) | `ParentReportRequest`, `Idempotency-Key` | `202 Accepted` / `200 OK` |
| `GET` | `/reports/preview/{student_id}` | `admin`/`teacher` | Preview generated narrative report | None | `200 OK` (`ParentReportPreview`) |
| `GET` | `/jobs/{job_id}` | Tenant Admin / Teacher / Creator | Inspect durable background job status & `JobAttempt` execution history (RLS bound) | None | `200 OK` (`JobStatusResponse`) |
| `POST` | `/jobs/{job_id}/cancel` | Tenant Admin / Teacher / Creator | Cancel eligible `PENDING` / `DISPATCHING` / `QUEUED` / `RETRYING` job (RLS bound) | None | `200 OK` / `409 Conflict` (`JobCancelResponse`) |

---

## 13. Observability Router (`/observability`)

| Method | Path | Auth / Role | Description | Request Body | Response |
|---|---|:---:|---|---|---|
| `GET` | `/observability/llm-usage-summary` | `admin` | Daily/monthly LLM token, INR cost, and quota summaries (RLS bound) | `?since_days=30` | `200 OK` (Usage & quota summary) |
| `GET` | `/observability/agent-traces/summary` | `admin` | LangGraph node call count/avg/max latency & recent runs (RLS bound) | `?since_days=30` | `200 OK` (Trace summary) |
| `GET` | `/observability/agent-traces/{trace_id}` | `admin` | Step-by-step trace trajectory for a single agent run (RLS bound) | None | `200 OK` (`{trace_id, steps}`) |
| `GET` | `/observability/jobs/summary` | `admin` | Background queue depth by status, wait/execution latency percentiles (`avg`/`p95`/`max`), reliability rates, and sanitized DLQ summary (RLS bound) | `?since_hours=24&dlq_limit=10` | `200 OK` (`JobObservabilitySummaryResponse`) |
| `GET` | `/metrics` | Optional Bearer (`PROMETHEUS_METRICS_TOKEN`, mandatory in production) | Prometheus 0.0.4 text exposition (HTTP latency/requests, DB pool gauges, Redis/coordination counters, circuit breakers, AI fallback/tokens, and worker queue metrics) | None | `200 OK` (`text/plain; version=0.0.4`) / `401` / `403` / `404` |

---

## 14. Tenant FinOps Router (`/finops`)

| Method | Path | Auth / Role | Description | Request Body | Response |
|---|---|:---:|---|---|---|
| `GET` | `/finops/usage/summary` | `admin` | Current day token & INR usage vs limits | None | `200 OK` (`TenantQuotaSummaryResponse`) |
| `GET` | `/finops/usage/daily` | `admin` | 30-day historical daily token and INR cost breakdown | `?days=30` | `200 OK` (`List[DailyUsageItem]`) |
| `GET` | `/finops/usage/categories` | `admin` | Usage breakdown by functional category | `?days=30` | `200 OK` (`List[CategoryUsageItem]`) |
| `GET` | `/finops/plans/current` | `admin` | Active plan subscription tier, limits, and risk reserve | None | `200 OK` (`CurrentPlanResponse`) |
| `GET` | `/finops/alerts` | `admin` | Active cost and usage threshold breach alerts | None | `200 OK` (`List[FinOpsAlertItem]`) |

---

## 15. Platform Admin FinOps Router (`/platform-admin/finops`)

| Method | Path | Auth / Role | Description | Request Body | Response |
|---|---|:---:|---|---|---|
| `GET` | `/platform-admin/finops/plans` | Platform Admin | Catalog of all available subscription quota plans | None | `200 OK` (`List[AIQuotaPlanResponse]`) |
| `POST` | `/platform-admin/finops/plans` | Platform Admin | Create new AI quota plan in catalog | `AIQuotaPlanCreate` | `201 Created` (`AIQuotaPlanResponse`) |
| `PUT` | `/platform-admin/finops/plans/{plan_id}` | Platform Admin | Update plan limits and active status | `AIQuotaPlanUpdate` | `200 OK` (`AIQuotaPlanResponse`) |
| `GET` | `/platform-admin/finops/quotas` | Platform Admin | Global tenant quota overview with usage stats | `?limit=50&offset=0` | `200 OK` (`TenantQuotaListResponse`) |
| `POST` | `/platform-admin/finops/quotas/{institution_id}/provision` | Platform Admin | Provision or reassign plan for tenant | `ProvisionQuotaRequest` | `200 OK` (`TenantAIQuotaResponse`) |
| `POST` | `/platform-admin/finops/quotas/{institution_id}/suspend` | Platform Admin | Suspend AI access for tenant | `SuspendQuotaRequest` | `200 OK` (`TenantAIQuotaResponse`) |
| `POST` | `/platform-admin/finops/quotas/{institution_id}/resume` | Platform Admin | Resume AI access for suspended tenant | `ResumeQuotaRequest` | `200 OK` (`TenantAIQuotaResponse`) |
| `POST` | `/platform-admin/finops/reconciliation/run` | Platform Admin | Trigger background sweep of orphaned reservations | None | `200 OK` (`ReconciliationSweeperResult`) |
| `POST` | `/platform-admin/finops/reconciliation/manual-settle` | Platform Admin | Post manual financial adjustment to tenant ledger | `ManualSettlementRequest` | `200 OK` (`FinancialAdjustmentResponse`) |
| `GET` | `/platform-admin/finops/audit-trail` | Platform Admin | Query immutable provisioning & settlement audit logs | `?institution_id=...&limit=50` | `200 OK` (`List[ProvisioningAuditLogItem]`) |

---

## 16. Realtime WebSocket Router (`/ws/ticket`, `/ws` & `/health/ws` — Phase 9 Steps 9.1–9.2)

| Method | Path | Auth / Role | Description | Request / Frames | Response / Close Behavior |
|---|---|:---:|---|---|---|
| `POST` | `/ws/ticket` | Authenticated (`get_current_user` + `get_tenant_context`, rate limited `ws_ticket_limiter`) | Exchange HTTP cookie/Bearer session for a 30s single-use opaque WebSocket ticket stored as SHA-256 digest in Redis | None (`X-Institution-Id` optional for multi-tenant users) | `200 OK` (`WSTicketResponse`: `ticket`, `expires_in_seconds`, `ws_path`, `institution_id`, `role`) / `401` / `403` / `429` / `503` |
| `WS` | `/ws` | Single-use `?ticket=` + Origin CSWSH check + short-lived DB check + per-message RBAC | Authenticated persistent versioned WebSocket endpoint closing immediately on invalid ticket (`4401`), bad Origin (`4403`), rate limit (`1013`), or unauthorized client event types (`FORBIDDEN_EVENT`) | `WSInboundEnvelope` JSON text (`<= 64 KiB`) | `WSEnvelope` (`system.welcome`, `system.pong`, `system.error`, `system.closing`) / `1001`, `1003`, `1008`, `1009`, `1013`, `4000`, `4008`, `4401`, `4403` |
| `GET` | `/health/ws` | Public health diagnostics (zero PII) | Active connection count, draining status, and heartbeat configuration snapshot | None | `200 OK` (`enabled`, `draining`, `active_connections`, `heartbeat_*`) |

