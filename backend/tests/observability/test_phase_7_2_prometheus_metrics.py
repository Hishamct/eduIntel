"""
backend/tests/observability/test_phase_7_2_prometheus_metrics.py

Phase 7 Step 7.2 Verification:
1. Low-cardinality firewall rejecting forbidden keys (`user_id`, `institution_id`, etc.).
2. Prometheus 0.0.4 exposition validity (cumulative buckets, escaping, zero duplicate `# TYPE`).
3. FastAPI HTTP metrics & route-template collapse (`UNMATCHED`, `/jobs/{job_id}`) + in-flight gauge.
4. AI provider metrics (requests, tokens, latency, Gemini->Groq fallback) & quota denials.
5. DB pool, coordination, circuit breakers, live Redis worker merge, and fail-soft `/metrics`.
6. `/metrics` Bearer token authorization & production fail-closed guard.
"""

from __future__ import annotations

import uuid
from collections import Counter
from unittest.mock import MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.coordination import coordination_metrics
from app.core.llm_provider import LLMProviderRegistry
from app.core.redis import redis_manager
from app.core.resilience import ProviderErrorCategory, get_circuit_breaker
from app.jobs.telemetry import clear_telemetry_sinks, register_telemetry_sink, unregister_telemetry_sink, worker_metrics
from app.main import app
from app.observability.metrics import (
    MetricCounter,
    MetricHistogram,
    PrometheusWorkerSink,
    http_requests_in_flight,
    record_ai_quota_denial,
    render_all_prometheus_metrics,
    reset_metrics,
)


@pytest.fixture(autouse=True)
def clean_prometheus_metrics():
    reset_metrics()
    yield
    reset_metrics()


class TestPhase72CardinalityAndFormat:
    def test_forbidden_high_cardinality_labels_fail_closed(self):
        with pytest.raises(ValueError, match="forbidden"):
            MetricCounter("bad_metric", "Bad", label_names=("institution_id",))

        with pytest.raises(ValueError, match="forbidden"):
            MetricHistogram("bad_hist", "Bad", label_names=("user_id",))

        good = MetricCounter("good_counter", "Good", label_names=("route",))
        with pytest.raises(ValueError, match="forbidden"):
            good.inc(1, route="/health", session_id="sess-123")

    def test_cumulative_histogram_escaping_and_deduplicated_types(self):
        hist = MetricHistogram(
            "unit_duration_ms",
            "Unit histogram",
            label_names=("route",),
            buckets=(10.0, 50.0, 100.0),
        )
        hist.observe(5.0, route='/test/"quoted"\nline')
        hist.observe(35.0, route='/test/"quoted"\nline')
        hist.observe(250.0, route='/test/"quoted"\nline')
        lines = "\n".join(hist.render_lines())

        assert r'route="/test/\"quoted\"\nline"' in lines
        assert 'le="10"} 1' in lines
        assert 'le="50"} 2' in lines
        assert 'le="100"} 2' in lines
        assert 'le="+Inf"} 3' in lines
        assert "_count" in lines and "} 3" in lines

        # Merging worker payload twice must never produce duplicate `# TYPE` headers
        worker_payload = {
            "queue": {"name": "arq:queue", "depth": 4},
            "daemons": {"worker": {"active_count": 1}},
            "metrics": {
                "counters": {"worker_completed_total": 3},
                "durations": {
                    "worker_execution_ms": {
                        "count": 1,
                        "sum_ms": 25.0,
                        "buckets": {"le_50": 1, "le_inf": 1},
                    }
                },
            },
        }
        rendered = render_all_prometheus_metrics(worker_payload)
        type_families = [ln.split()[2] for ln in rendered.splitlines() if ln.startswith("# TYPE ")]
        counts = Counter(type_families)
        assert all(v == 1 for v in counts.values()), f"Duplicate # TYPE detected: {counts}"
        assert "eduintel_worker_queue_depth" in rendered
        assert "eduintel_worker_completed_total 3" in rendered


class TestPhase72HTTPAndResilienceMetrics:
    @pytest.mark.asyncio
    async def test_http_metrics_route_template_cardinality_and_live_redis_scrape(self):
        await redis_manager.initialize()
        assert redis_manager.is_reachable is True

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            r1 = await client.get("/health")
            r2 = await client.get(f"/unknown-probe/{uuid.uuid4()}")
            r3 = await client.get("/health/workers")
            scrape = await client.get("/metrics")

        assert r1.status_code == 200
        assert r2.status_code == 404
        assert r3.status_code == 200
        assert scrape.status_code == 200
        assert scrape.headers["content-type"].startswith("text/plain; version=0.0.4")

        body = scrape.text
        assert http_requests_in_flight.get() == 0
        assert 'eduintel_http_requests_total{method="GET",route="/health",status_class="2xx"} 1' in body
        assert 'eduintel_http_requests_total{method="GET",route="UNMATCHED",status_class="4xx"} 1' in body
        assert "unknown-probe" not in body
        assert "eduintel_http_request_duration_ms_bucket" in body
        assert "eduintel_db_pool_size" in body
        assert "eduintel_redis_reachable 1" in body
        assert "eduintel_coordination_stream_reservations_acquired_total" in body
        assert 'eduintel_circuit_breaker_state{circuit="gemini_llm"} 0' in body
        assert "eduintel_worker_queue_depth" in body

    @pytest.mark.asyncio
    async def test_metrics_endpoint_fail_soft_when_redis_down_and_tracks_open_circuit(self):
        breaker = get_circuit_breaker("smtp_delivery")
        for _ in range(settings.CIRCUIT_BREAKER_FAILURE_THRESHOLD):
            breaker.record_failure(ProviderErrorCategory.TRANSIENT, RuntimeError("relay down"))

        coordination_metrics.increment("rate_limit_blocked_total", 2)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            scrape = await client.get("/metrics")

        assert scrape.status_code == 200
        assert "eduintel_redis_reachable 0" in scrape.text
        assert 'eduintel_circuit_breaker_state{circuit="smtp_delivery"} 2' in scrape.text
        assert "eduintel_coordination_rate_limit_blocked_total 2" in scrape.text


class TestPhase72AIQuotaAndSecurity:
    def test_llm_registry_fallback_and_quota_denial_metrics(self, monkeypatch):
        from app.core import llm_client

        # Primary succeeds first
        registry = LLMProviderRegistry()
        text_ok, _ = registry.generate_text("Explain Newton's first law cleanly.")
        assert text_ok

        # Primary hits 429 -> fallback to Groq succeeds
        monkeypatch.setattr(
            llm_client._gemini_client.models,
            "generate_content",
            MagicMock(side_effect=Exception("429 RESOURCE_EXHAUSTED")),
        )
        text_fb, usage_fb = registry.generate_text("Explain osmosis concisely.")
        assert usage_fb.provider == "groq"

        record_ai_quota_denial(code="QUOTA_EXCEEDED", limit_type="daily_cost_inr")

        rendered = render_all_prometheus_metrics()
        assert 'eduintel_ai_requests_total{provider="gemini"' in rendered
        assert 'eduintel_ai_requests_total{provider="groq"' in rendered
        assert 'eduintel_ai_fallback_total{from_provider="gemini",to_provider="groq",operation="generate_text"} 1' in rendered
        assert 'eduintel_ai_tokens_total{provider="gemini",token_type="input"} 15' in rendered
        assert 'eduintel_ai_tokens_total{provider="groq",token_type="output"} 25' in rendered
        assert 'eduintel_ai_quota_denials_total{code="QUOTA_EXCEEDED",limit_type="daily_cost_inr"} 1' in rendered

    def test_prometheus_worker_sink_tracks_events(self):
        sink = PrometheusWorkerSink()
        clear_telemetry_sinks()
        register_telemetry_sink(sink)
        try:
            worker_metrics.emit_event("dispatcher.sweep", {"claimed": 2})
            worker_metrics.emit_event("worker.job_finished", {"job_type": "rag.ingest"})
        finally:
            unregister_telemetry_sink(sink)

        rendered = render_all_prometheus_metrics()
        assert 'eduintel_worker_sink_events_total{event_name="dispatcher.sweep"} 1' in rendered
        assert 'eduintel_worker_sink_events_total{event_name="worker.job_finished"} 1' in rendered

    @pytest.mark.asyncio
    async def test_metrics_endpoint_auth_and_feature_toggle(self, monkeypatch):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Disabled toggle -> 404
            monkeypatch.setattr(settings, "PROMETHEUS_METRICS_ENABLED", False)
            assert (await client.get("/metrics")).status_code == 404
            monkeypatch.setattr(settings, "PROMETHEUS_METRICS_ENABLED", True)

            # 2. Production without token -> 403 fail closed
            monkeypatch.setattr(settings, "ENVIRONMENT", "production")
            monkeypatch.setattr(settings, "PROMETHEUS_METRICS_TOKEN", None)
            assert (await client.get("/metrics")).status_code == 403

            # 3. Configured token -> 401 without valid bearer, 200 with valid bearer
            monkeypatch.setattr(settings, "PROMETHEUS_METRICS_TOKEN", "prom-scrape-secret-99")
            assert (await client.get("/metrics")).status_code == 401
            assert (await client.get("/metrics", headers={"Authorization": "Bearer wrong"})).status_code == 401
            ok_resp = await client.get("/metrics", headers={"Authorization": "Bearer prom-scrape-secret-99"})
            assert ok_resp.status_code == 200
