"""
backend/tests/observability/test_phase_7_3_sentry_monitoring.py

Phase 7 Step 7.3 Verification:
1. Fail-soft initialization when `SENTRY_ENABLED=False` or `SENTRY_DSN=None` (zero network sockets).
2. Recursive `before_send` and `before_breadcrumb` scrubbing of emails, Aadhaar, Indian phones,
   JWTs, Bearer tokens, cookies, Authorization headers, and encrypted job envelopes.
3. Automatic enrichment of `correlation_id` and active OpenTelemetry `trace_id` tags.
4. FastAPI middleware exception capture & `SentryWorkerSink` DLQ / sweep-error forwarding.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
import sentry_sdk
from fastapi import APIRouter
from httpx import ASGITransport, AsyncClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.core.config import settings
from app.jobs.telemetry import (
    clear_telemetry_sinks,
    register_telemetry_sink,
    unregister_telemetry_sink,
    worker_metrics,
)
from app.main import app
from app.observability.logging import reset_correlation_id, set_correlation_id
from app.observability.otel import get_tracer, init_opentelemetry, shutdown_opentelemetry
from app.observability.sentry import (
    SentryWorkerSink,
    capture_exception_safely,
    init_sentry,
    is_sentry_active,
    scrub_sentry_breadcrumb,
    scrub_sentry_event,
    shutdown_sentry,
)


class _CapturingTransport(sentry_sdk.Transport):
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.envelopes: list[Any] = []

    def capture_envelope(self, envelope) -> None:  # type: ignore[override]
        self.envelopes.append(envelope)
        for item in envelope.items:
            if item.headers.get("type") == "event":
                payload = item.payload.json
                if isinstance(payload, dict):
                    self.events.append(payload)


@pytest.fixture
def capturing_sentry(monkeypatch):
    transport = _CapturingTransport()
    monkeypatch.setattr(settings, "SENTRY_ENABLED", True)
    monkeypatch.setattr(settings, "SENTRY_RELEASE", "eduintel@test-7.3")
    ok = init_sentry("eduintel-test", dsn="https://public@example.invalid/1", transport=transport)
    assert ok is True
    assert is_sentry_active() is True
    try:
        yield transport
    finally:
        shutdown_sentry()
        sentry_sdk.init(dsn=None)


class TestPhase73SentryPiiScrubbingAndCorrelation:
    def test_sentry_disabled_fails_soft_without_sockets(self, monkeypatch):
        monkeypatch.setattr(settings, "SENTRY_ENABLED", False)
        monkeypatch.setattr(settings, "SENTRY_DSN", None)
        assert init_sentry("eduintel-test") is False

    def test_before_send_and_breadcrumb_scrubs_all_pii_and_secrets(self, monkeypatch):
        exporter = InMemorySpanExporter()
        monkeypatch.setattr(settings, "OTEL_ENABLED", True)
        init_opentelemetry("eduintel-test", span_exporter=exporter)
        corr_tok = set_correlation_id("corr-sentry-7301")

        try:
            tracer = get_tracer("tests.sentry")
            with tracer.start_as_current_span("sentry.test.span") as span:
                expected_trace_id = f"{span.get_span_context().trace_id:032x}"
                raw_event = {
                    "message": "Crash for student aarav@school.edu Aadhaar 1234 5678 9012 Bearer secret-tok-123",
                    "user": {
                        "id": "u-1",
                        "email": "aarav@school.edu",
                        "ip_address": "203.0.113.5",
                        "username": "aarav",
                    },
                    "request": {
                        "headers": {
                            "Authorization": "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxIn0.sig",
                            "Cookie": "access_token=jwtval",
                            "X-Correlation-ID": "corr-sentry-7301",
                        },
                        "cookies": {"access_token": "jwtval"},
                        "query_string": "token=abc&phone=+919876543210",
                        "data": {"password": "hunter2", "parent_email": "parent@example.com"},
                    },
                    "extra": {
                        "envelope": "encrypted-blob",
                        "safe_metric": 42,
                    },
                    "breadcrumbs": {
                        "values": [
                            {
                                "message": "Contacted +91 9876543210 with jwt eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIyIn0.sig2",
                                "data": {"authorization": "Bearer xyz"},
                            }
                        ]
                    },
                }
                scrubbed = scrub_sentry_event(raw_event)
        finally:
            reset_correlation_id(corr_tok)
            shutdown_opentelemetry()

        assert scrubbed is not None
        assert "aarav@school.edu" not in scrubbed["message"]
        assert "1234 5678 9012" not in scrubbed["message"]
        assert "secret-tok-123" not in scrubbed["message"]
        assert "[REDACTED-EMAIL]" in scrubbed["message"]
        assert "[REDACTED-AADHAAR]" in scrubbed["message"]

        assert "email" not in scrubbed["user"]
        assert "ip_address" not in scrubbed["user"]
        assert "username" not in scrubbed["user"]
        assert scrubbed["request"]["headers"]["Authorization"] == "[REDACTED]"
        assert scrubbed["request"]["headers"]["Cookie"] == "[REDACTED]"
        assert scrubbed["request"]["cookies"] == "[REDACTED]"
        assert "hunter2" not in str(scrubbed["request"]["data"])
        assert "parent@example.com" not in str(scrubbed["request"]["data"])
        assert scrubbed["extra"]["envelope"] == "[REDACTED]"
        assert scrubbed["extra"]["safe_metric"] == 42

        crumb = scrubbed["breadcrumbs"]["values"][0]
        assert "9876543210" not in crumb["message"]
        assert "[REDACTED_JWT]" in crumb["message"]
        assert crumb["data"]["authorization"] == "[REDACTED]"

        assert scrubbed["tags"]["correlation_id"] == "corr-sentry-7301"
        assert scrubbed["tags"]["trace_id"] == expected_trace_id

        direct_crumb = scrub_sentry_breadcrumb({"message": "mail test@domain.org", "data": {"api_key": "secret-1"}})
        assert direct_crumb is not None
        assert direct_crumb["message"] == "mail [REDACTED-EMAIL]"
        assert direct_crumb["data"]["api_key"] == "[REDACTED]"

    def test_capture_exception_safely_emits_scrubbed_event(self, capturing_sentry):
        corr_tok = set_correlation_id("corr-capture-exc-73")
        try:
            try:
                raise RuntimeError("SMTP failure for parent@school.edu PAN ABCDE1234F")
            except RuntimeError as exc:
                event_id = capture_exception_safely(
                    exc,
                    tags={"component": "mailer"},
                    extra={"envelope": "top-secret-blob", "attempt": 3},
                )
        finally:
            reset_correlation_id(corr_tok)

        assert event_id is not None
        assert len(capturing_sentry.events) == 1
        evt = capturing_sentry.events[0]
        exc_msg = evt["exception"]["values"][0]["value"]
        assert "parent@school.edu" not in exc_msg
        assert "ABCDE1234F" not in exc_msg
        assert "[REDACTED-EMAIL]" in exc_msg
        assert "[REDACTED-PAN]" in exc_msg
        assert evt["tags"]["correlation_id"] == "corr-capture-exc-73"
        assert evt["tags"]["component"] == "mailer"
        assert evt["extra"]["envelope"] == "[REDACTED]"
        assert evt["extra"]["attempt"] == 3


class TestPhase73FastAPIAndWorkerSink:
    @pytest.mark.asyncio
    async def test_fastapi_unhandled_exception_captured_with_correlation_id(self, capturing_sentry):
        route_path = f"/__test_sentry_crash_{uuid.uuid4().hex[:8]}"
        crash_router = APIRouter()

        @crash_router.get(route_path)
        async def _crash():
            raise RuntimeError("Boom for student.leak@school.edu +91 9876543210")

        app.include_router(crash_router)
        try:
            transport = ASGITransport(app=app, raise_app_exceptions=False)
            async with AsyncClient(transport=transport, base_url="http://testserver") as client:
                resp = await client.get(
                    route_path,
                    headers={"X-Correlation-ID": "corr-fastapi-500-73"},
                )
            assert resp.status_code == 500
        finally:
            app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", None) != route_path]

        assert len(capturing_sentry.events) >= 1
        evt = capturing_sentry.events[-1]
        assert evt["tags"]["correlation_id"] == "corr-fastapi-500-73"
        assert evt["tags"]["route"] == route_path
        serialized = str(evt)
        assert "student.leak@school.edu" not in serialized
        assert "9876543210" not in serialized

    def test_sentry_worker_sink_captures_only_terminal_failures_and_sweep_errors(self, capturing_sentry):
        sink = SentryWorkerSink()
        clear_telemetry_sinks()
        register_telemetry_sink(sink)
        corr_tok = set_correlation_id("corr-worker-dlq-73")
        try:
            # Non-error events must NOT trigger Sentry events
            worker_metrics.emit_event("dispatcher.sweep", {"claimed": 2})
            worker_metrics.emit_event("worker.job_finished", {"job_type": "rag.ingest", "outcome": "completed"})
            assert len(capturing_sentry.events) == 0

            # Terminal job failure + sweep error MUST capture scrubbed events
            worker_metrics.emit_event(
                "worker.job_finished",
                {
                    "job_type": "rag.ingest_study_material",
                    "outcome": "failed",
                    "error_type": "NonRetryableJobError",
                    "payload": "sensitive-envelope",
                },
            )
            worker_metrics.emit_event("dispatcher.sweep_error", {"error_type": "OperationalError"})
        finally:
            reset_correlation_id(corr_tok)
            unregister_telemetry_sink(sink)

        assert len(capturing_sentry.events) == 2
        dlq_evt, sweep_evt = capturing_sentry.events
        assert dlq_evt["tags"]["job_type"] == "rag.ingest_study_material"
        assert dlq_evt["tags"]["correlation_id"] == "corr-worker-dlq-73"
        assert dlq_evt["extra"]["payload"] == "[REDACTED]"
        assert sweep_evt["tags"]["worker_event"] == "dispatcher.sweep_error"
