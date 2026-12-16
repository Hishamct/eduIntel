# EduIntel AI — Real-Time Communication & WebSocket Architecture (Phase 9)

This document defines the architecture, wire protocol, lifecycle safety invariants, and observability contracts for EduIntel's WebSocket layer ([`backend/app/realtime/`](file:///home/dell/projects/eduIntel/backend/app/realtime/) and [`frontend/src/realtime/`](file:///home/dell/projects/eduIntel/frontend/src/realtime/)).

---

## 1. Current Scope vs. Staged Phase 9 Rollout

- **Implemented — Step 9.1 (Transport Substrate & Lifecycle Manager):**
  - Versioned JSON wire envelope (`WSEnvelope` / `WSInboundEnvelope`, `version = 1`), explicit close codes (`WSCloseCode`), pre-parse frame byte caps (`WS_MAX_MESSAGE_BYTES = 65536`), single-writer bounded outbound queues (`WS_OUTBOUND_QUEUE_SIZE = 128`), worker/per-user caps, periodic `system.ping` heartbeats with stale zombie eviction, `1001 Going Away` shutdown draining, low-cardinality Prometheus metrics (`eduintel_ws_*`), and auto-reconnecting React/JS client (`EduIntelWebSocketClient` + `useWebSocket`).
- **Implemented — Step 9.2 (Ticket Auth, CSWSH Origin Guard, DB Identity Binding & RBAC):**
  - Ephemeral single-use opaque ticket issuance (`POST /ws/ticket`, 30s TTL) bound server-side via `get_current_user` + `get_tenant_context`, stored strictly as SHA-256 digests in Redis (`SET EX` + atomic `GETDEL`, failing closed `503` in production if Redis is down).
  - Fail-closed `WS /ws` handshake (`4401` on missing/reused/expired tickets, `4403` on non-allowlisted browser `Origin` headers or suspended memberships/institutions, `1013` on handshake rate limits).
  - Short-lived DB identity re-verification closing `AsyncSession` immediately before entering the long-lived socket receive loop (zero idle DB connection hoarding), per-message RBAC (`authorize_inbound_event`), live revocation on `/auth/logout` and `PATCH /institutions/{id}/status`, and frontend `createApiTicketProvider` wiring.
- **Implemented — Step 9.3 (Redis Pub/Sub Multi-Worker Fan-Out & Presence Coordination):**
  - Dedicated non-timeout `PSUBSCRIBE eduintel:{env}:*:ws:events` subscriber (`RedisPubSubRelay`, `socket_timeout=None`) isolated from `redis_manager`'s short-timeout command pool, with exponential reconnect backoff and OTel trace propagation.
  - Echo-free origin fast-path (`origin_worker_id`), standalone `ARQ`-safe publishers (`publish_user_event`, `publish_institution_event`), fail-closed channel-to-tenant verification (`verify_channel_message`), cluster-wide TTL-bounded Redis ZSET presence + oldest-tab eviction (`RedisPresenceTracker`), cross-worker logout/suspension revocation, and fail-soft local fallback if Redis drops.
- **Implemented — Step 9.4 (Interactive AI Assistant Streaming over WebSockets):**
  - Bidirectional streaming (`ai.prompt` / `ai.cancel` $\to$ `ai.started` / `ai.token` / `ai.done` / `ai.error`) in `WSAssistantCoordinator` ([ai_stream.py](file:///home/dell/projects/eduIntel/backend/app/realtime/ai_stream.py)), strictly restricted to `student` role parity.
  - Runs decoupled from the WebSocket receive loop so `ai.cancel`, `cancel_previous: true` steering, `system.ping`, and disconnects interrupt immediately while enforcing `ai_query_limiter`, `_checkout_portal_lease`, `institutional_stream_manager` (`10`-stream/tenant Redis cap), `MeteredRequestContext`, Zero-DB generation, `StreamingValidationBuffer` (`384`-char lookahead holdback), and `_release_lease_when_quiescent`.
  - Upgraded [PortalAssistantWidget.jsx](file:///home/dell/projects/eduIntel/frontend/src/components/PortalAssistantWidget.jsx) to stream progressive tokens, provide an accessible **Stop** (`ai.cancel`) button, and fall back transparently to HTTP `POST /agents/portal-assistant/chat` when disconnected.
- **Implemented — Step 9.5 (Live Classroom Rooms, Roster Sync & Real-Time RAG/Job Progress):**
  - Database-verified classroom rooms (`classroom.join` / `classroom.leave` / `classroom.announce` $\to$ `classroom.joined`, `classroom.left`, `classroom.roster`, `classroom.announcement`) implemented in [`classroom.py`](file:///home/dell/projects/eduIntel/backend/app/realtime/classroom.py) checking `StudentProfile` (`grade-section`) for students and `Timetable` (`institution_id`, `teacher_id`, `class_section`) for teachers inside short-lived tenant-RLS sessions (`app.current_institution_id`).
  - Extended [`pubsub.py`](file:///home/dell/projects/eduIntel/backend/app/realtime/pubsub.py) with tenant-isolated `"room"` scope + `publish_room_event()`, and [`presence.py`](file:///home/dell/projects/eduIntel/backend/app/realtime/presence.py) with TTL-bounded Redis ZSET + Hash Lua scripts (`RedisRoomRosterTracker`, renewed on `run_heartbeat_sweep` and cleaned on `disconnect` / `leave_room`).
  - Added post-commit fail-soft pushes: `rag.progress` from [`rag/jobs.py`](file:///home/dell/projects/eduIntel/backend/app/rag/jobs.py), `job.status` from [`jobs/worker.py`](file:///home/dell/projects/eduIntel/backend/app/jobs/worker.py), and institution `classroom.announcement` from `POST /announcements/`.
  - Added `eduintel_ws_classroom_events_total{event_type}` Prometheus telemetry and upgraded [`StudyMaterials.jsx`](file:///home/dell/projects/eduIntel/frontend/src/pages/teacher/StudyMaterials.jsx) to update ingestion status badges live on `rag.progress` while preserving 3-second polling fallback whenever WebSocket is disconnected.
- **Implemented — Step 9.6 (Live Examinations & Quizzes):**
  - Added multi-tenant PostgreSQL tables `live_exams`, `live_exam_questions`, and `live_exam_submissions` (Migration [`0036`](file:///home/dell/projects/eduIntel/backend/alembic/versions/0036_a8b9c0d1e2f3_add_live_exam_tables.py)) with `FORCE ROW LEVEL SECURITY`, split command policies, server `clock_timestamp()` deadlines (`ends_at`), and `UNIQUE (exam_id, question_id, student_id)` duplicate fencing.
  - Built [`backend/app/exams/`](file:///home/dell/projects/eduIntel/backend/app/exams/service.py) REST APIs (`POST /exams/`, `GET /exams/`, `GET /exams/{id}`, `GET /exams/{id}/monitor`, `POST /exams/{id}/start`, `POST /exams/{id}/end`, `POST /exams/{id}/submit` HTTP fallback) and [`ExamRealtimeCoordinator`](file:///home/dell/projects/eduIntel/backend/app/realtime/exams.py) (`exam.started`, `exam.question`, `exam.tick` countdown with fail-soft Redis `SET NX EX` dedupe, `exam.submit`, `exam.receipt`, `exam.progress`, `exam.ended`, `exam.sync` reconnect recovery).
  - Enforced strict answer-key stripping (`correct_option_index` and grading verdicts omitted for students while `LIVE`), idempotent `client_submission_id` replay detection, and lazy-loaded [`LiveExams.jsx`](file:///home/dell/projects/eduIntel/frontend/src/pages/student/LiveExams.jsx) views for `/teacher/live-exams` and `/student/live-exams`.
- **Implemented — Step 9.7 (Real-Time Persistent Notifications):**
  - Added durable multi-tenant `notifications` table (Migration [`0037`](file:///home/dell/projects/eduIntel/backend/alembic/versions/0037_b9c0d1e2f3a4_add_notifications_table.py)) with `FORCE ROW LEVEL SECURITY`, split command policies, `eduintel_app` grants, partial unread inbox index (`ix_notifications_unread_inbox`), and idempotency unique index (`uq_notifications_inst_recipient_idem`).
  - Built [`backend/app/notifications/`](file:///home/dell/projects/eduIntel/backend/app/notifications/service.py) REST APIs (`GET /notifications/`, `GET /notifications/unread-count`, `PATCH /notifications/{id}/read`, `POST /notifications/read-all`) and [`WSNotificationCoordinator`](file:///home/dell/projects/eduIntel/backend/app/realtime/notifications.py) handling bidirectional `notification.mark_read` / `notification.mark_all_read` $\to$ `notification.read` / `notification.read_all` multi-tab sync.
  - Wired post-commit notification producers (`notification.created`) across `POST /teacher/attendance` (`absent` alerts with teacher-section authorization), `POST /admin/timetable` (teacher + section students), `POST /announcements/` (durable catch-up inbox rows alongside `classroom.announcement`), `PATCH /teacher/homework/{id}/grade`, and `POST /teacher/assignments`.
  - Integrated [`NotificationCenter.jsx`](file:///home/dell/projects/eduIntel/frontend/src/components/NotificationCenter.jsx) into [`TopBar.jsx`](file:///home/dell/projects/eduIntel/frontend/src/components/ui/TopBar.jsx) for authenticated non-platform-admin tenant sessions with live unread badge updates, multi-tab read sync, and REST fallback when disconnected.
- **Implemented — Step 9.8 (Load, Failover, Backpressure & Leak Hardening — Phase 9 Complete):**
  - Optimized [`RedisPresenceTracker.renew_connections()`](file:///home/dell/projects/eduIntel/backend/app/realtime/presence.py) and `RedisRoomRosterTracker.renew_rooms()` with chunked `100`-command Redis Lua pipelines (`transaction=False`) to eliminate serial heartbeat RTT storms at 1,000+ sockets.
  - Hardened [`ManagedConnection.claim_slow_consumer_eviction()`](file:///home/dell/projects/eduIntel/backend/app/realtime/connection.py) (single-shot eviction latch eliminating duplicate cleanup task storms), atomic frame-0 `system.welcome` queueing before `_connections` exposure in [`WebSocketManager.connect()`](file:///home/dell/projects/eduIntel/backend/app/realtime/manager.py), and bounded `asyncio.Semaphore(32)` concurrent dead-socket sweep in `run_heartbeat_sweep()`.
  - Built [`backend/scripts/ws_load_test.py`](file:///home/dell/projects/eduIntel/backend/scripts/ws_load_test.py) and [`test_ws_load_and_failure.py`](file:///home/dell/projects/eduIntel/backend/tests/realtime/test_ws_load_and_failure.py): verified **1,050/1,050 live TCP WebSockets** across 2 Uvicorn workers (`350/350` cross-worker Pub/Sub room fan-out delivered at `25.06 ms` mean / `31.47 ms` p95, `0` cross-tenant leaks, `0` residual connections after drain), **1,200** manager sockets under `tracemalloc` (`< 50 MB` delta), Redis Pub/Sub reconnect recovery, slow-consumer `1008` isolation, and 100-cycle zero-task/zero-dict leak verification.
- **Phase 9 Status:** 🟢 **VERIFIED & COMPLETED (Steps 9.1–9.8 Verified)**.

---

## 2. Wire Protocol & Envelope Schema (`schemas.py`)

Every JSON text frame follows `WS_PROTOCOL_VERSION = 1` with `extra="forbid"`:

```json
{
  "type": "system.welcome",
  "version": 1,
  "payload": {
    "connection_id": "a1b2c3d4...",
    "protocol_version": 1,
    "heartbeat_interval_seconds": 20.0,
    "heartbeat_timeout_seconds": 45.0
  },
  "timestamp": "2026-12-14T05:30:00Z",
  "correlation_id": "corr-router-9001"
}
```

- **Pre-Decode Size Guard:** `parse_inbound_frame()` measures UTF-8 byte length **before** calling `json.loads()`, failing fast with close code `1009 MESSAGE_TOO_BIG` (`WSCloseCode.MESSAGE_TOO_BIG`) if exceeding `WS_MAX_MESSAGE_BYTES`.
- **Binary Rejection & Key-Flood Protection:** Binary WebSocket frames close immediately (`1003 UNSUPPORTED_DATA`), inbound `payload` objects are capped at 32 top-level keys, and `correlation_id` values pass [`sanitize_correlation_id`](file:///home/dell/projects/eduIntel/backend/app/observability/logging.py#L40-L47) (CRLF injection protection).

---

## 3. Lifecycle Safety Invariants (`connection.py`, `manager.py`, `router.py`)

1. **HTTP Middleware Bypass Compensation:** Because Starlette `@app.middleware("http")` does not execute on `scope["type"] == "websocket"`, [`websocket_endpoint`](file:///home/dell/projects/eduIntel/backend/app/realtime/router.py) explicitly checks [`is_maintenance_mode()`](file:///home/dell/projects/eduIntel/backend/app/core/maintenance.py#L16-L19) (`1013 Try Again Later`), binds `correlation_id` in `ContextVar` via `set_correlation_id`/`reset_correlation_id`, and emits bounded `ws.connect` / `ws.disconnect` OpenTelemetry spans.
2. **Single-Writer Queue & Slow-Consumer Backpressure:** Each `ManagedConnection` owns a dedicated `_writer_loop` draining a bounded `asyncio.Queue` (`WS_OUTBOUND_QUEUE_SIZE=128`). Enqueue overflow (`QueueFull`) trips `slow_consumer` cleanup and closes only the offending socket (`1008 Policy Violation`) so healthy tenants never block.
3. **Non-Blocking Lock Discipline:** `WebSocketManager._lock` guards only in-memory dictionary mutations (`_connections`, `_user_connections`, `_institution_connections`) and never wraps `await websocket.send_text(...)` or `await websocket.close(...)`.
4. **Capacity Caps & Oldest-Tab Eviction:** Global worker sockets cap at `WS_MAX_CONNECTIONS_PER_WORKER = 2000` (`1013`), while per-user sockets cap at `WS_MAX_CONNECTIONS_PER_USER = 5` by evicting the oldest tab cleanly (`4008`).
5. **Lifespan Shutdown Drain Order (`main.py`):** During shutdown, `websocket_manager.shutdown(timeout=5.0)` runs **right after** ML quiescence and **before** Redis closure (`redis_manager.close()`) and telemetry shutdown (`shutdown_opentelemetry()`), sending `system.closing` + `1001 Going Away`.
6. **Edge Proxy Alignment:** Mounting `/ws` directly in FastAPI lets local clients connect to `ws://localhost:8000/ws` and Docker/Caddy clients connect via `/api/ws` (`frontend/Caddyfile` strips `/api` and forwards HTTP Upgrade natively to `backend:8000`).

---

## 4. Frontend Client (`frontend/src/realtime/`)

- [`protocol.js`](file:///home/dell/projects/eduIntel/frontend/src/realtime/protocol.js): `resolveWebSocketUrl()` derives `ws://` / `wss://` cleanly from `VITE_API_URL` (supporting both full origins and relative `/api` proxy bases).
- [`ticket.js`](file:///home/dell/projects/eduIntel/frontend/src/realtime/ticket.js): `createApiTicketProvider()` exchanges authenticated session cookies/Bearer + `X-Institution-Id` via `POST /ws/ticket` into single-use `?ticket=...` query params and marks `401`/`403` errors terminal so `wsClient.js` never loops failed reconnects.
- [`wsClient.js`](file:///home/dell/projects/eduIntel/frontend/src/realtime/wsClient.js): `EduIntelWebSocketClient` fetches a fresh single-use ticket before every connect/reconnect (aborting safely if `disconnect()` runs mid-flight), auto-replies `system.pong` to `system.ping`, adapts client watchdog timeouts from `system.welcome`, buffers outbound events up to 50 frames while connecting, reconnects with `±20%` jittered exponential backoff (`1s -> 30s` cap), and halts reconnect loops on terminal close codes (`1000`, `1008`, `4008`, `4401`, `4403`).
- [`useWebSocket.js`](file:///home/dell/projects/eduIntel/frontend/src/realtime/useWebSocket.js): React hook defaulting to `createApiTicketProvider()`, preserving dynamic event subscriptions across reconnects, and cleanly closing sockets on unmount.
