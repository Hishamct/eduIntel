"""
backend/tests/observability/test_phase_7_1_tracing_and_logging.py

Phase 7 Step 7.1 Verification:
1. Validated `X-Correlation-ID` generation, passthrough, and CRLF/oversized spoofing rejection.
2. Structured JSON logging with OTel trace/span enrichment & secret/JWT redaction.
3. Low-cardinality FastAPI HTTP spans + LangGraph `@traced_node` child spans +
   literal-sanitized PostgreSQL SQLAlchemy spans.
4. End-to-end distributed trace propagation across HTTP -> `enqueue_job()` (PostgreSQL
   outbox) -> `process_job_delivery()` (ARQ worker) with zero-trust Redis preservation.
5. `OTelWorkerTelemetrySink` span event bridging and sensitive-attribute filtering.
"""

from __future__ import annotations

import io
import json
import logging
import os
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from opentelemetry import context as otel_context
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.database import engine
from app.institutions.models import Institution
from app.jobs.dispatcher import OutboxDispatcher
from app.jobs.registry import JobExecutionContext, job_registry
from app.jobs.service import enqueue_job
from app.jobs.telemetry import clear_telemetry_sinks, register_telemetry_sink, unregister_telemetry_sink, worker_metrics
from app.jobs.worker import process_job_delivery
from app.main import app
from app.observability.logging import (
    CorrelationContextFilter,
    JsonLogFormatter,
    get_correlation_id,
    redact_sensitive_log_text,
    reset_correlation_id,
    sanitize_correlation_id,
    set_correlation_id,
)
from app.observability.otel import (
    OTelWorkerTelemetrySink,
    get_tracer,
    init_opentelemetry,
    sanitize_sql_statement,
    shutdown_opentelemetry,
)
from app.observability.tracing import traced_node
from tests.conftest import TEST_DATABASE_URL, assert_safe_test_database


def _build_role_url(role: str, env_var: str) -> str:
    explicit = os.getenv(env_var)
    if explicit and explicit.strip():
        assert_safe_test_database(explicit)
        return explicit.strip()
    base = make_url(TEST_DATABASE_URL)
    return base.set(username=role, password="eduintel_dev").render_as_string(hide_password=False)


@asynccontextmanager
async def _role_session_factory(role: str, env_var: str):
    url = _build_role_url(role, env_var)
    role_engine = create_async_engine(url, future=True, poolclass=NullPool)
    factory = async_sessionmaker(bind=role_engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    try:
        yield factory
    finally:
        await role_engine.dispose()


@asynccontextmanager
async def _isolated_institution():
    inst_id = uuid.uuid4()
    mig_url = os.getenv("MIGRATION_DATABASE_URL") or TEST_DATABASE_URL
    assert_safe_test_database(mig_url)
    mig_engine = create_async_engine(mig_url, future=True, poolclass=NullPool)
    mig_factory = async_sessionmaker(bind=mig_engine, class_=AsyncSession, expire_on_commit=False)

    async with mig_factory() as s:
        async with s.begin():
            s.add(
                Institution(
                    id=inst_id,
                    name=f"Phase71 Test Inst {inst_id.hex[:8]}",
                    slug=f"p71-test-{inst_id.hex[:8]}",
                    is_active=True,
                )
            )
    try:
        yield inst_id
    finally:
        async with mig_factory() as cleanup:
            async with cleanup.begin():
                await cleanup.execute(
                    text("DELETE FROM public.job_attempts WHERE institution_id = :iid"),
                    {"iid": inst_id},
                )
                await cleanup.execute(
                    text("DELETE FROM public.job_outbox WHERE institution_id = :iid"),
                    {"iid": inst_id},
                )
                await cleanup.execute(
                    text("DELETE FROM public.background_jobs WHERE institution_id = :iid"),
                    {"iid": inst_id},
                )
                await cleanup.execute(
                    text("DELETE FROM public.institutions WHERE id = :iid"),
                    {"iid": inst_id},
                )
        await mig_engine.dispose()


@pytest.fixture
def memory_otel(monkeypatch):
    exporter = InMemorySpanExporter()
    monkeypatch.setattr(settings, "OTEL_ENABLED", True)
    monkeypatch.setattr(settings, "OTEL_TRACE_DB_QUERIES", True)
    init_opentelemetry("eduintel-test", span_exporter=exporter, sample_rate=1.0)
    try:
        yield exporter
    finally:
        shutdown_opentelemetry()
        exporter.clear()


class TestPhase71CorrelationAndLogging:
    def test_correlation_id_sanitization_blocks_crlf_and_oversized_inputs(self):
        assert sanitize_correlation_id("req-abc_123.XYZ") == "req-abc_123.XYZ"
        assert sanitize_correlation_id("  trace-98765432  ") == "trace-98765432"
        assert sanitize_correlation_id("bad\r\nheader-inject") is None
        assert sanitize_correlation_id("short") is None
        assert sanitize_correlation_id("a" * 65) is None
        assert sanitize_correlation_id("bad spaces here") is None

    def test_json_formatter_enriches_trace_context_and_redacts_secrets(self, memory_otel):
        corr_token = set_correlation_id("corr-phase71-unit")
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(JsonLogFormatter())
        handler.addFilter(CorrelationContextFilter(service_name="eduintel-unit"))

        test_logger = logging.getLogger("tests.phase71.logging")
        test_logger.setLevel(logging.INFO)
        test_logger.propagate = False
        test_logger.addHandler(handler)

        try:
            tracer = get_tracer("tests.logging")
            with tracer.start_as_current_span("unit.log_span") as span:
                span_ctx = span.get_span_context()
                test_logger.info(
                    "Auth failure with Authorization=Bearer supersecret.token.value password=hunter2 "
                    "jwt=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjMifQ.sigpart"
                )
        finally:
            test_logger.removeHandler(handler)
            reset_correlation_id(corr_token)

        parsed = json.loads(stream.getvalue().strip())
        assert parsed["level"] == "INFO"
        assert parsed["service"] == "eduintel-unit"
        assert parsed["correlation_id"] == "corr-phase71-unit"
        assert parsed["trace_id"] == f"{span_ctx.trace_id:032x}"
        assert parsed["span_id"] == f"{span_ctx.span_id:016x}"
        assert "supersecret.token.value" not in parsed["message"]
        assert "hunter2" not in parsed["message"]
        assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in parsed["message"]
        assert "[REDACTED]" in parsed["message"]
        assert "[REDACTED_JWT]" in parsed["message"]

    def test_redact_sensitive_log_text_preserves_normal_text(self):
        msg = "Teacher queued rag.ingest_study_material for job_id=1234"
        assert redact_sensitive_log_text(msg) == msg


class TestPhase71HTTPAndLangGraphTracing:
    @pytest.mark.asyncio
    async def test_http_middleware_correlation_id_and_low_cardinality_spans(self, memory_otel):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp_valid = await client.get("/health", headers={"X-Correlation-ID": "client-req-12345678"})
            resp_malformed = await client.get(
                "/nonexistent-probe/999999",
                headers={"X-Correlation-ID": "invalid\nCRLF\tvalue"},
            )

        assert resp_valid.status_code == 200
        assert resp_valid.headers["X-Correlation-ID"] == "client-req-12345678"
        assert resp_valid.headers.get("traceparent", "").startswith("00-")

        assert resp_malformed.status_code == 404
        generated_corr = resp_malformed.headers["X-Correlation-ID"]
        assert len(generated_corr) == 32
        assert generated_corr != "invalid\nCRLF\tvalue"

        spans = memory_otel.get_finished_spans()
        names = [s.name for s in spans]
        assert "GET /health" in names
        assert "GET UNMATCHED" in names
        assert not any("999999" in n for n in names)

    @pytest.mark.asyncio
    async def test_traced_node_emits_child_otel_spans_and_preserves_trace_steps(self, memory_otel):
        @traced_node("retrieve")
        def sync_retrieve(state: dict) -> dict:
            return {**state, "docs": ["chunk-1"]}

        @traced_node("execute_tools")
        async def async_tools(state: dict) -> dict:
            return {**state, "tools": ["ok"]}

        tracer = get_tracer("tests.langgraph")
        with tracer.start_as_current_span("agent.turn") as root_span:
            s1 = sync_retrieve({"trace_steps": []})
            s2 = await async_tools(s1)

        assert [step["node_name"] for step in s2["trace_steps"]] == ["retrieve", "execute_tools"]
        spans = {s.name: s for s in memory_otel.get_finished_spans()}
        assert "langgraph.node.retrieve" in spans
        assert "langgraph.node.execute_tools" in spans
        assert spans["langgraph.node.retrieve"].context.trace_id == root_span.get_span_context().trace_id
        assert spans["langgraph.node.execute_tools"].context.trace_id == root_span.get_span_context().trace_id


class TestPhase71DatabaseAndWorkerPropagation:
    def test_sql_statement_sanitizer_strips_literals_and_classifies(self):
        op, sanitized = sanitize_sql_statement(
            "SELECT * FROM users WHERE email = 'secret.student@school.edu' AND age = 14"
        )
        assert op == "SELECT"
        assert "secret.student@school.edu" not in sanitized
        assert "14" not in sanitized
        assert "'?'" in sanitized

    @pytest.mark.asyncio
    async def test_sqlalchemy_engine_emits_sanitized_db_span(self, memory_otel):
        tracer = get_tracer("tests.db")
        with tracer.start_as_current_span("db.parent") as parent:
            async with engine.connect() as conn:
                res = await conn.execute(
                    text("SELECT :secret_val AS marker WHERE 42 = 42"),
                    {"secret_val": "PII_STUDENT_SECRET_DO_NOT_LEAK"},
                )
                assert res.scalar() == "PII_STUDENT_SECRET_DO_NOT_LEAK"

        spans = memory_otel.get_finished_spans()
        db_spans = [s for s in spans if s.name == "db.postgresql.SELECT"]
        assert len(db_spans) >= 1
        latest = db_spans[-1]
        assert latest.context.trace_id == parent.get_span_context().trace_id
        stmt_attr = str(latest.attributes.get("db.statement", ""))
        assert "PII_STUDENT_SECRET_DO_NOT_LEAK" not in stmt_attr
        assert "42" not in stmt_attr

    @pytest.mark.asyncio
    async def test_distributed_trace_propagates_across_outbox_to_worker_without_redis_leak(self, memory_otel):
        captured_in_handler: dict[str, object] = {}

        async def _test_handler(ctx: JobExecutionContext) -> dict[str, object]:
            captured_in_handler["correlation_id"] = get_correlation_id()
            captured_in_handler["payload_keys"] = sorted(ctx.payload.keys())
            captured_in_handler["has_telemetry_key"] = "_telemetry" in ctx.payload
            return {"ok": True}

        job_type = f"phase71.test_trace_{uuid.uuid4().hex[:8]}"
        job_registry.register(
            job_type,
            _test_handler,
            max_attempts=2,
            timeout_seconds=15,
        )

        async with _isolated_institution() as inst_id:
            async with (
                _role_session_factory("eduintel_app", "DATABASE_URL") as app_factory,
                _role_session_factory("eduintel_dispatcher", "DISPATCHER_DATABASE_URL") as disp_factory,
                _role_session_factory("eduintel_worker", "WORKER_DATABASE_URL") as worker_factory,
            ):
                # 1. Enqueue inside an active HTTP-like span + correlation context
                corr_token = set_correlation_id("corr-e2e-trace-9988")
                tracer = get_tracer("tests.e2e")
                try:
                    with tracer.start_as_current_span("POST /teacher/study-materials") as origin_span:
                        origin_trace_id = origin_span.get_span_context().trace_id
                        async with app_factory() as db:
                            async with db.begin():
                                await db.execute(
                                    text("SELECT set_config('app.current_institution_id', :iid, true)"),
                                    {"iid": str(inst_id)},
                                )
                                job = await enqueue_job(
                                    db,
                                    institution_id=inst_id,
                                    job_type=job_type,
                                    payload={"document_name": "physics-notes.pdf"},
                                )
                finally:
                    reset_correlation_id(corr_token)

                assert "_telemetry" in job.payload
                assert job.payload["_telemetry"]["correlation_id"] == "corr-e2e-trace-9988"
                assert job.payload["_telemetry"]["traceparent"].startswith(f"00-{origin_trace_id:032x}-")

                # 2. OutboxDispatcher claims + publishes to mocked ARQ Redis with zero-trust pointers ONLY
                fake_redis = AsyncMock()
                dispatcher = OutboxDispatcher(session_factory=disp_factory, redis_pool=fake_redis)
                acked = await dispatcher.run_once()
                assert acked >= 1

                matched_call = next(
                    c for c in fake_redis.enqueue_job.call_args_list if c.kwargs.get("job_id") == str(job.id)
                )
                assert set(matched_call.kwargs.keys()) == {
                    "job_id",
                    "dispatch_token",
                    "dispatch_generation",
                    "_job_id",
                    "_queue_name",
                }
                dispatch_tok = uuid.UUID(matched_call.kwargs["dispatch_token"])

                # 3. Worker claims via fn_resolve_and_claim_job in a fresh empty context
                assert get_correlation_id() is None
                empty_ctx_tok = otel_context.attach(otel_context.Context())
                try:
                    outcome = await process_job_delivery(
                        session_factory=worker_factory,
                        job_id=job.id,
                        dispatch_token=dispatch_tok,
                        worker_id="worker-phase71-test",
                    )
                finally:
                    otel_context.detach(empty_ctx_tok)

        assert outcome == "completed"
        assert captured_in_handler["correlation_id"] == "corr-e2e-trace-9988"
        assert captured_in_handler["has_telemetry_key"] is False
        assert captured_in_handler["payload_keys"] == ["document_name"]
        assert get_correlation_id() is None  # Cleanly reset after delivery

        worker_spans = [s for s in memory_otel.get_finished_spans() if s.name == f"jobs.execute.{job_type}"]
        assert len(worker_spans) == 1
        assert worker_spans[0].context.trace_id == origin_trace_id
        assert worker_spans[0].attributes.get("eduintel.correlation_id") == "corr-e2e-trace-9988"

    def test_otel_worker_telemetry_sink_records_safe_span_events(self, memory_otel):
        sink = OTelWorkerTelemetrySink()
        clear_telemetry_sinks()
        register_telemetry_sink(sink)
        try:
            tracer = get_tracer("tests.sink")
            with tracer.start_as_current_span("sink.parent"):
                worker_metrics.increment("worker_completed_total", 1, attributes={"job.type": "rag.ingest"})
                worker_metrics.record_duration("worker_execution_ms", 42.5, job_type="rag.ingest")
                worker_metrics.emit_event(
                    "worker.job_finished",
                    {"job_type": "rag.ingest", "payload": "SECRET_SHOULD_STRIP", "token": "JWT_SECRET"},
                )
        finally:
            unregister_telemetry_sink(sink)

        span = memory_otel.get_finished_spans()[-1]
        event_names = [ev.name for ev in span.events]
        assert "worker.counter" in event_names
        assert "worker.duration" in event_names
        assert "worker.job_finished" in event_names
        job_ev = next(ev for ev in span.events if ev.name == "worker.job_finished")
        assert "payload" not in job_ev.attributes
        assert "token" not in job_ev.attributes
        assert job_ev.attributes["job_type"] == "rag.ingest"
