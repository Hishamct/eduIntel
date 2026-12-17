import asyncio
import hmac
import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from opentelemetry import context as otel_context
from opentelemetry.trace import SpanKind, Status, StatusCode
from sqlalchemy import text

from app.admin.router import router as admin_router
from app.agents.router import router as agents_router
from app.announcements.router import router as announcements_router
from app.auth.router import router as auth_router
from app.core.config import settings
from app.core.database import engine
from app.core.maintenance import is_maintenance_mode
from app.exams.router import router as exams_router
from app.institutions.router import router as institutions_router
from app.jobs.router import router as jobs_router
from app.ml.router import router as ml_router
from app.notifications.router import router as notifications_router
from app.observability.langfuse import init_langfuse, shutdown_langfuse
from app.observability.logging import (
    configure_structured_logging,
    reset_correlation_id,
    resolve_or_generate_correlation_id,
    set_correlation_id,
)
from app.observability.metrics import (
    PrometheusWorkerSink,
    http_requests_in_flight,
    record_ai_quota_denial,
    record_http_request,
    render_all_prometheus_metrics,
)
from app.observability.otel import (
    OTelWorkerTelemetrySink,
    extract_trace_context,
    get_tracer,
    init_opentelemetry,
    shutdown_opentelemetry,
)
from app.observability.quota.errors import (
    MissingUsagePolicyPendingError,
    PricingVersionNotFoundError,
    QuotaExceededError,
    TenantQuotaNotConfiguredError,
    TenantQuotaSuspendedError,
)
from app.observability.quota.router import router as finops_router
from app.observability.router import router as observability_router
from app.observability.sentry import (
    SentryWorkerSink,
    capture_exception_safely,
    init_sentry,
    shutdown_sentry,
)
from app.ocr.router import router as ocr_router
from app.rag.router import router as rag_router
from app.realtime.exams import ws_exam_coordinator
from app.realtime.manager import websocket_manager
from app.realtime.router import router as realtime_router
from app.reports.router import router as reports_router
from app.student.router import router as student_router
from app.teacher.router import router as teacher_router
from app.users.router import router as users_router

logger = logging.getLogger("app.main")


async def verify_unprivileged_db_user(db_engine=None):
    """
    Startup assertion: verifies that runtime database role does NOT have
    SUPERUSER, BYPASSRLS, CREATEROLE, or CREATEDB directly, via inheritance, or via SET ROLE.
    In PostgreSQL 16, traverses pg_auth_members considering inherit_option and set_option.
    """
    if db_engine is None:
        db_engine = engine

    check_query = text(
        """
        WITH RECURSIVE role_tree AS (
            SELECT r.oid, r.rolname, r.rolsuper, r.rolbypassrls, r.rolcreaterole, r.rolcreatedb,
                   true AS can_inherit, true AS can_set
            FROM pg_roles r
            WHERE r.rolname = current_user
            UNION
            SELECT parent.oid, parent.rolname, parent.rolsuper, parent.rolbypassrls,
                   parent.rolcreaterole, parent.rolcreatedb,
                   (rt.can_inherit AND m.inherit_option) AS can_inherit,
                   (rt.can_set AND m.set_option) AS can_set
            FROM pg_auth_members m
            JOIN role_tree rt ON m.member = rt.oid
            JOIN pg_roles parent ON m.roleid = parent.oid
        )
        SELECT rolname, rolsuper, rolbypassrls, rolcreaterole, rolcreatedb, can_inherit, can_set
        FROM role_tree
        WHERE (can_inherit AND (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb))
           OR (can_set AND (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb));
        """
    )
    async with db_engine.connect() as conn:
        res = await conn.execute(check_query)
        violating_roles = res.fetchall()
        if violating_roles:
            role_details = [
                f"{r.rolname} (rolsuper={r.rolsuper}, rolbypassrls={r.rolbypassrls}, "
                f"rolcreaterole={r.rolcreaterole}, rolcreatedb={r.rolcreatedb})"
                for r in violating_roles
            ]
            raise RuntimeError(
                f"FATAL: Database connection role has unconstrained superuser, bypassrls, "
                f"createrole, or createdb privileges: {role_details}. "
                "Row-Level Security cannot be guaranteed. The application database user must be unprivileged."
            )


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 0. Configure structured JSON logging, OTel tracing, Prometheus & Sentry sinks (Phase 7)
    otel_sink = OTelWorkerTelemetrySink()
    prom_sink = PrometheusWorkerSink()
    sentry_sink = SentryWorkerSink()
    try:
        configure_structured_logging()
        init_opentelemetry()
        init_sentry()
        init_langfuse()
        from app.jobs.telemetry import register_telemetry_sink

        register_telemetry_sink(otel_sink)
        register_telemetry_sink(prom_sink)
        register_telemetry_sink(sentry_sink)
    except Exception as exc:
        logger.warning("[startup] Non-fatal error initializing Phase 7 observability: %s", exc)

    # 1. Validate guardrail regex patterns at startup (ADR-0010)
    try:
        from app.guardrails.redos_guard import validate_patterns_at_startup

        validate_patterns_at_startup()
    except Exception as exc:
        raise RuntimeError(f"FATAL: Guardrail pattern validation failed on startup: {exc}") from exc

    # 2. Verify unprivileged database role on startup
    try:
        await verify_unprivileged_db_user()
    except Exception as exc:
        if settings.ENVIRONMENT == "production":
            raise RuntimeError(
                f"FATAL: Database privilege check failed to execute in production: {exc}"
            ) from exc
        print(f"[startup] WARNING: Database privilege check skipped in {settings.ENVIRONMENT} mode: {exc}")

    # 2b. Fail-closed production configuration & secrets preflight (Phase 8 Step 8.1)
    if settings.is_production and settings.PREFLIGHT_STRICT_IN_PRODUCTION:
        from app.core.preflight import assert_production_ready

        assert_production_ready(settings)

    # 3. Register primary event loop for Stage 7.3 cross-thread metered AI dispatch
    try:
        from app.observability.quota.adapter import register_main_event_loop

        register_main_event_loop(asyncio.get_running_loop())
    except Exception as exc:
        logger.warning("Failed to register main event loop for metered AI adapter: %s", exc)

    # 4. Initialize shared asynchronous Redis connection pool (Phase 6 Step 6.1)
    try:
        from app.core.redis import redis_manager

        await redis_manager.initialize()
    except Exception as exc:
        logger.warning("[startup] Non-fatal error during Redis pool initialization: %s", exc)

    # 4b. Start WebSocket heartbeat & lifecycle supervisor (Phase 9 Step 9.1)
    if settings.WS_ENABLED:
        websocket_manager.start()

    yield

    # 5. Shutdown sequence: Graceful ML & Telemetry Quiescence (Phase 5 Step 3.6 Stage 4)
    try:
        from app.ml.router import wait_for_ml_quiescence

        await wait_for_ml_quiescence(timeout=5.0)
    except Exception as exc:
        logger.warning("[shutdown] Non-fatal error during ML quiescence drain: %s", exc)

    # 5b. Shutdown sequence: Stop active exam timers & drain WebSocket connections (Phase 9)
    try:
        await ws_exam_coordinator.shutdown()
    except Exception as exc:
        logger.warning("[shutdown] Non-fatal error shutting down live exam timers: %s", exc)
    try:
        await websocket_manager.shutdown()
    except Exception as exc:
        logger.warning("[shutdown] Non-fatal error during WebSocket shutdown drain: %s", exc)

    # 6. Shutdown sequence: Close Redis connection pool (Phase 6 Step 6.1)
    try:
        from app.core.redis import redis_manager

        await redis_manager.close()
    except Exception as exc:
        logger.warning("[shutdown] Non-fatal error closing Redis pool: %s", exc)

    # 7. Shutdown sequence: Flush & close OTel, Sentry & telemetry sinks (Phase 7)
    try:
        from app.jobs.telemetry import unregister_telemetry_sink

        unregister_telemetry_sink(otel_sink)
        unregister_telemetry_sink(prom_sink)
        unregister_telemetry_sink(sentry_sink)
        shutdown_sentry()
        shutdown_langfuse()
        shutdown_opentelemetry()
    except Exception as exc:
        logger.warning("[shutdown] Non-fatal error shutting down observability: %s", exc)


app = FastAPI(title="EduIntel AI", lifespan=lifespan)


@app.middleware("http")
async def maintenance_mode_middleware(request: Request, call_next):
    """
    Coordinated Deployment-Wide Quiescence Middleware (ADR-0009):
    When maintenance flag is engaged across container replicas, immediately blocks
    incoming mutating writes (POST, PUT, PATCH, DELETE) with HTTP 503 and Retry-After header.
    Read requests (GET, HEAD, OPTIONS) and health probes are permitted.
    """
    if is_maintenance_mode():
        if request.url.path not in ("/health", "/health/") and request.method in ("POST", "PUT", "PATCH", "DELETE"):
            return JSONResponse(
                status_code=503,
                content={
                    "detail": "Service Unavailable: System undergoing consistent backup snapshot. Writes are paused.",
                    "code": "MAINTENANCE_MODE_ACTIVE",
                },
                headers={"Retry-After": "30"},
            )
    return await call_next(request)


@app.middleware("http")
async def tracing_and_correlation_middleware(request: Request, call_next):
    """
    Phase 7 Step 7.1 Middleware:
    - Validates/assigns bounded `X-Correlation-ID` for structured logging & tracing.
    - Extracts W3C `traceparent`/`tracestate` headers and starts a SERVER OTel span.
    - Updates span name post-dispatch with low-cardinality route template (never raw IDs).
    """
    corr_id = resolve_or_generate_correlation_id(request.headers.get("X-Correlation-ID"))
    request.state.correlation_id = corr_id
    corr_token = set_correlation_id(corr_id)

    parent_ctx, _ = extract_trace_context(request.headers)
    ctx_token = otel_context.attach(parent_ctx)
    tracer = get_tracer("app.http")
    method = request.method.upper()
    started_at = time.monotonic()
    http_requests_in_flight.inc(1)

    with tracer.start_as_current_span(
        f"{method} HTTP",
        kind=SpanKind.SERVER,
        attributes={
            "http.request.method": method,
            "eduintel.correlation_id": corr_id,
        },
    ) as span:
        try:
            response = await call_next(request)
        except Exception as exc:
            duration_ms = (time.monotonic() - started_at) * 1000.0
            route = request.scope.get("route")
            route_path = getattr(route, "path", None)
            span_target = route_path if route_path else "UNMATCHED"
            span.update_name(f"{method} {span_target}")
            if route_path:
                span.set_attribute("http.route", route_path)
            span.set_attribute("error.type", type(exc).__name__)
            span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
            record_http_request(method, span_target, 500, duration_ms)
            capture_exception_safely(exc, tags={"route": span_target, "http.method": method})
            http_requests_in_flight.dec(1)
            otel_context.detach(ctx_token)
            reset_correlation_id(corr_token)
            raise

        duration_ms = (time.monotonic() - started_at) * 1000.0
        route = request.scope.get("route")
        route_path = getattr(route, "path", None)
        span_target = route_path if route_path else "UNMATCHED"
        span.update_name(f"{method} {span_target}")
        if route_path:
            span.set_attribute("http.route", route_path)
        span.set_attribute("http.response.status_code", response.status_code)
        if response.status_code >= 500:
            span.set_status(Status(StatusCode.ERROR, f"HTTP {response.status_code}"))
        else:
            span.set_status(Status(StatusCode.OK))
        record_http_request(method, span_target, response.status_code, duration_ms)
        http_requests_in_flight.dec(1)

        response.headers["X-Correlation-ID"] = corr_id
        span_ctx = span.get_span_context()
        if span_ctx and span_ctx.is_valid:
            response.headers["traceparent"] = (
                f"00-{span_ctx.trace_id:032x}-{span_ctx.span_id:016x}-{int(span_ctx.trace_flags):02x}"
            )

        otel_context.detach(ctx_token)
        reset_correlation_id(corr_token)
        return response


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# -----------------------------------------------------------------------------
# Stage 7.3 Quota Engine Exception Handlers (Clean HTTP Status Mapping)
# -----------------------------------------------------------------------------


@app.exception_handler(QuotaExceededError)
async def quota_exceeded_handler(request: Request, exc: QuotaExceededError):
    record_ai_quota_denial(code=exc.code, limit_type=exc.limit_type)
    return JSONResponse(
        status_code=429,
        content={"detail": str(exc), "code": exc.code, "limit_type": exc.limit_type},
    )


@app.exception_handler(TenantQuotaSuspendedError)
async def tenant_suspended_handler(request: Request, exc: TenantQuotaSuspendedError):
    record_ai_quota_denial(code=exc.code, limit_type="suspended")
    return JSONResponse(
        status_code=403,
        content={"detail": str(exc), "code": exc.code},
    )


@app.exception_handler(TenantQuotaNotConfiguredError)
async def tenant_not_configured_handler(request: Request, exc: TenantQuotaNotConfiguredError):
    record_ai_quota_denial(code=exc.code, limit_type="unconfigured")
    return JSONResponse(
        status_code=403,
        content={"detail": str(exc), "code": exc.code},
    )


@app.exception_handler(PricingVersionNotFoundError)
async def pricing_not_found_handler(request: Request, exc: PricingVersionNotFoundError):
    return JSONResponse(
        status_code=503,
        content={"detail": "Active AI pricing configuration unavailable.", "code": exc.code},
    )


@app.exception_handler(MissingUsagePolicyPendingError)
async def missing_usage_policy_handler(request: Request, exc: MissingUsagePolicyPendingError):
    return JSONResponse(
        status_code=502,
        content={
            "detail": "Provider usage metadata incomplete and missing-usage settlement policy is pending approval.",
            "code": exc.code,
        },
    )

app.include_router(auth_router)
app.include_router(users_router)
app.include_router(institutions_router)
app.include_router(student_router)
app.include_router(teacher_router)
app.include_router(admin_router)
app.include_router(ocr_router)
app.include_router(rag_router)
app.include_router(announcements_router)
app.include_router(agents_router)
app.include_router(ml_router)
app.include_router(reports_router)
app.include_router(observability_router)
app.include_router(finops_router)
app.include_router(jobs_router)
app.include_router(exams_router)
app.include_router(notifications_router)
app.include_router(realtime_router)


@app.get("/health")
def health_check():
    return {
        "status": "ok",
        "maintenance": is_maintenance_mode(),
    }


@app.get("/health/redis")
async def redis_health_check():
    """
    Operational Redis health probe (Phase 6 Step 6.1 & Step 6.4).
    Performs bounded connectivity ping, measures latency, and returns safe pool metadata
    plus label-free distributed coordination metrics.
    Returns HTTP 200 when reachable, HTTP 503 when degraded or unreachable.
    Never exposes credentials or internal connection strings.
    """
    from app.core.coordination import coordination_metrics
    from app.core.redis import redis_manager
    from app.core.resilience import get_all_circuit_snapshots

    health = await redis_manager.check_health()
    health["coordination"] = coordination_metrics.snapshot()
    health["circuits"] = get_all_circuit_snapshots()
    status_code = 200 if health["reachable"] else 503
    return JSONResponse(status_code=status_code, content=health)


@app.get("/health/workers")
async def workers_health_check(require_daemons: bool = False):
    """
    Operational background worker & queue health probe (Phase 6 Step 6.6).
    Reads global Redis daemon heartbeats, ARQ queue depth, and label-free telemetry
    counters without querying tenant PostgreSQL data or exposing credentials/PII.
    """
    from app.core.coordination import coordination_metrics
    from app.core.redis import redis_manager
    from app.core.resilience import get_all_circuit_snapshots
    from app.jobs.telemetry import build_worker_health_report

    redis_health = await redis_manager.check_health()
    redis_reachable = bool(redis_health.get("reachable"))
    redis_latency_ms = redis_health.get("latency_ms")

    if redis_reachable:
        try:
            async with redis_manager.client_context() as client:
                payload, status_code = await build_worker_health_report(
                    client,
                    redis_reachable=True,
                    redis_latency_ms=redis_latency_ms,
                    require_daemons=require_daemons,
                )
        except Exception:
            payload, status_code = await build_worker_health_report(
                None,
                redis_reachable=False,
                redis_latency_ms=redis_latency_ms,
                require_daemons=require_daemons,
            )
    else:
        payload, status_code = await build_worker_health_report(
            None,
            redis_reachable=False,
            redis_latency_ms=redis_latency_ms,
            require_daemons=require_daemons,
        )

    payload["coordination"] = coordination_metrics.snapshot()
    payload["circuits"] = get_all_circuit_snapshots()
    return JSONResponse(status_code=status_code, content=payload)


@app.get("/metrics")
async def prometheus_metrics_endpoint(request: Request):
    """
    Prometheus 0.0.4 metrics exposition endpoint (Phase 7 Step 7.2).
    Protected by `PROMETHEUS_METRICS_ENABLED` and `PROMETHEUS_METRICS_TOKEN`
    (constant-time Bearer comparison; fails closed in production when unset).
    """
    if not getattr(settings, "PROMETHEUS_METRICS_ENABLED", True):
        return JSONResponse(status_code=404, content={"detail": "Metrics exposition disabled."})

    configured_token = getattr(settings, "PROMETHEUS_METRICS_TOKEN", None)
    if settings.is_production and not configured_token:
        return JSONResponse(
            status_code=403,
            content={"detail": "Metrics scraping requires PROMETHEUS_METRICS_TOKEN in production."},
        )

    if configured_token:
        auth_header = request.headers.get("Authorization", "")
        prefix = "Bearer "
        supplied = auth_header[len(prefix) :].strip() if auth_header.startswith(prefix) else ""
        if not supplied or not hmac.compare_digest(supplied, configured_token):
            return JSONResponse(status_code=401, content={"detail": "Invalid metrics bearer token."})

    worker_health_payload: dict | None = None
    if getattr(settings, "PROMETHEUS_INCLUDE_REDIS_WORKER_METRICS", True):
        try:
            from app.core.redis import redis_manager
            from app.jobs.telemetry import build_worker_health_report

            if redis_manager.is_reachable:
                async with redis_manager.client_context() as client:
                    worker_health_payload, _ = await build_worker_health_report(
                        client,
                        redis_reachable=True,
                        redis_latency_ms=None,
                        require_daemons=False,
                    )
        except Exception:
            worker_health_payload = None

    rendered = render_all_prometheus_metrics(worker_health_payload)
    return PlainTextResponse(
        content=rendered,
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )

