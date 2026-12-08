"""
backend/tests/jobs/test_worker_observability.py

Hermetic unit tests for Phase 6 Step 6.6 (Worker Observability Foundations):
- WorkerMetricsRegistry histogram buckets, low-cardinality counters, and sink hooks.
- OutboxDispatcher, Worker process_job_delivery, and JobReaper telemetry & fail-soft Redis heartbeats.
- `/health/workers` operational probe status codes (`200` healthy vs `503` degraded/stale).
- `/observability/jobs/summary` RBAC enforcement & sanitized response validation.
- Prometheus exposition renderer & CLI `--check-role` readiness probe.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.tenant import TenantContext, get_tenant_context, get_tenant_db
from app.jobs.dispatcher import ClaimedOutboxItem, OutboxDispatcher
from app.jobs.models import JobStatus
from app.jobs.reaper import JobReaper
from app.jobs.registry import NonRetryableJobError, job_registry
from app.jobs.telemetry import (
    WorkerMetricsRegistry,
    build_worker_health_report,
    clear_telemetry_sinks,
    publish_daemon_heartbeat,
    register_telemetry_sink,
    render_prometheus_metrics,
    worker_metrics,
)
from app.jobs.telemetry import (
    _main as telemetry_cli_main,
)
from app.jobs.worker import process_job_delivery
from app.main import app
from app.users.dependencies import get_current_user


@pytest.fixture(scope="module", autouse=True)
def verify_and_prepare_test_database():
    """Overrides DB setup for offline unit tests."""
    pass


@pytest.fixture(autouse=True)
def reset_telemetry_state():
    worker_metrics.reset()
    clear_telemetry_sinks()
    yield
    worker_metrics.reset()
    clear_telemetry_sinks()


def _make_session_factory(execute_side_effects):
    session = AsyncMock()
    session.execute = AsyncMock(side_effect=execute_side_effects)

    begin_cm = MagicMock()
    begin_cm.__aenter__ = AsyncMock(return_value=session)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)

    session_cm = MagicMock()
    session_cm.__aenter__ = AsyncMock(return_value=session)
    session_cm.__aexit__ = AsyncMock(return_value=False)

    return MagicMock(return_value=session_cm), session


class _FakeRedis:
    """Minimal async in-memory Redis mock supporting hash, ZSET, and scan/get/setex."""

    def __init__(self, *, fail_on_writes: bool = False) -> None:
        self.kv: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.zsets: dict[str, int] = {}
        self.fail_on_writes = fail_on_writes

    async def ping(self) -> bool:
        return True

    async def setex(self, key: str, ttl: int, value: str) -> bool:
        if self.fail_on_writes:
            raise RedisConnectionError("redis down")
        self.kv[key] = value
        self.ttls[key] = ttl
        return True

    async def delete(self, key: str) -> int:
        self.kv.pop(key, None)
        self.ttls.pop(key, None)
        return 1

    async def get(self, key: str | bytes):
        k = key.decode("utf-8") if isinstance(key, bytes) else key
        val = self.kv.get(k)
        return val.encode("utf-8") if isinstance(val, str) else val

    async def scan(self, cursor: int = 0, match: str | None = None, count: int = 100):
        import fnmatch

        pat = match or "*"
        matched = [k.encode("utf-8") for k in self.kv if fnmatch.fnmatch(k, pat)]
        return 0, matched

    async def hincrby(self, key: str, field: str, amount: int) -> int:
        if self.fail_on_writes:
            raise RedisConnectionError("redis down")
        h = self.hashes.setdefault(key, {})
        new_val = int(h.get(field, 0)) + amount
        h[field] = str(new_val)
        return new_val

    async def hincrbyfloat(self, key: str, field: str, amount: float) -> float:
        if self.fail_on_writes:
            raise RedisConnectionError("redis down")
        h = self.hashes.setdefault(key, {})
        new_val = float(h.get(field, 0.0)) + amount
        h[field] = str(new_val)
        return new_val

    async def hgetall(self, key: str) -> dict[bytes, bytes]:
        return {k.encode("utf-8"): v.encode("utf-8") for k, v in self.hashes.get(key, {}).items()}

    async def expire(self, key: str, ttl: int) -> bool:
        self.ttls[key] = ttl
        return True

    async def zcard(self, key: str) -> int:
        return self.zsets.get(key, 0)

    async def enqueue_job(self, *args, **kwargs):
        if self.fail_on_writes:
            raise RedisConnectionError("redis down")
        self.zsets[kwargs.get("_queue_name", "arq:queue")] = self.zsets.get(kwargs.get("_queue_name", "arq:queue"), 0) + 1
        return SimpleNamespace(job_id=kwargs.get("_job_id"))

    async def aclose(self) -> None:
        return None


class TestMetricsRegistryAndHooks:
    def test_histogram_buckets_and_per_job_type_stats(self):
        reg = WorkerMetricsRegistry()
        reg.increment("worker_delivered_total", 2)
        reg.record_duration("worker_execution_ms", 42.5, job_type="email.send", outcome="completed")
        reg.record_duration("worker_execution_ms", 620.0, job_type="rag.ingest", outcome="failed")

        snap = reg.snapshot()
        assert snap["counters"]["worker_delivered_total"] == 2
        hist = snap["durations"]["worker_execution_ms"]
        assert hist["count"] == 2
        assert hist["max_ms"] == 620.0
        assert hist["buckets"]["le_50"] == 1
        assert hist["buckets"]["le_500"] == 1
        assert hist["buckets"]["le_1000"] == 2
        assert hist["buckets"]["le_inf"] == 2
        assert snap["by_job_type"]["email.send"]["completed"] == 1
        assert snap["by_job_type"]["rag.ingest"]["failed"] == 1

    def test_phase_7_sink_hook_receives_events_and_is_exception_isolated(self):
        events = []

        class GoodSink:
            def on_counter(self, name, amount, attributes=None):
                events.append(("counter", name, amount, attributes))

            def on_duration_ms(self, metric_name, duration_ms, attributes=None):
                events.append(("duration", metric_name, round(duration_ms, 1), attributes))

            def on_event(self, event_name, attributes=None):
                events.append(("event", event_name, attributes))

        class BrokenSink:
            def on_counter(self, name, amount, attributes=None):
                raise RuntimeError("boom")

            def on_duration_ms(self, metric_name, duration_ms, attributes=None):
                raise RuntimeError("boom")

            def on_event(self, event_name, attributes=None):
                raise RuntimeError("boom")

        register_telemetry_sink(BrokenSink())
        register_telemetry_sink(GoodSink())

        worker_metrics.increment("dispatcher_sweeps_total", 1, attributes={"daemon.role": "dispatcher"})
        worker_metrics.record_duration("worker_execution_ms", 125.0, job_type="system.noop", outcome="completed")
        worker_metrics.emit_event("worker.job_finished", {"outcome": "completed"})

        assert any(e[0] == "counter" and e[1] == "dispatcher_sweeps_total" for e in events)
        assert any(e[0] == "duration" and e[3]["job.outcome"] == "completed" for e in events)
        assert any(e[0] == "event" and e[1] == "worker.job_finished" for e in events)


class TestDaemonTelemetryInstrumentation:
    @pytest.mark.asyncio
    async def test_dispatcher_emits_counters_duration_and_heartbeat(self):
        item1 = ClaimedOutboxItem(10, uuid.uuid4(), uuid.uuid4(), 1)
        claim_rows = MagicMock()
        claim_rows.fetchall.return_value = [
            SimpleNamespace(
                outbox_id=item1.outbox_id,
                job_id=item1.job_id,
                institution_id=uuid.uuid4(),
                queue_name="default",
                payload={},
                dispatch_token=item1.dispatch_token,
                dispatch_generation=1,
            )
        ]
        ack_rows = MagicMock()
        ack_rows.fetchall.return_value = [SimpleNamespace(outbox_id=item1.outbox_id, job_id=item1.job_id)]
        factory, _ = _make_session_factory([claim_rows, ack_rows])

        fake_redis = _FakeRedis()
        dispatcher = OutboxDispatcher(session_factory=factory, redis_pool=fake_redis, instance_id="disp-test-1")
        acked = await dispatcher.run_once()

        assert acked == 1
        snap = worker_metrics.snapshot()
        assert snap["counters"]["dispatcher_sweeps_total"] == 1
        assert snap["counters"]["dispatcher_claimed_total"] == 1
        assert snap["counters"]["dispatcher_published_total"] == 1
        assert snap["counters"]["dispatcher_acked_total"] == 1
        assert snap["durations"]["dispatcher_sweep_ms"]["count"] == 1
        assert any("worker_health:dispatcher:disp-test-1" in k for k in fake_redis.kv)

    @pytest.mark.asyncio
    async def test_reaper_fail_soft_when_redis_unavailable(self):
        stale_res = MagicMock()
        stale_res.fetchall.return_value = [SimpleNamespace(reaped_job_id=uuid.uuid4(), new_status="RETRYING", attempt_count=1)]
        lost_res = MagicMock()
        lost_res.fetchall.return_value = [SimpleNamespace(recovered_job_id=uuid.uuid4(), new_status="FAILED")]
        factory, _ = _make_session_factory([stale_res, lost_res])

        down_redis = _FakeRedis(fail_on_writes=True)
        reaper = JobReaper(session_factory=factory, redis_client=down_redis, instance_id="reaper-test-1")
        res = await reaper.run_once()

        # PG sweep still completes uninterrupted even though Redis failed
        assert res.stale_reaped_count == 1
        assert res.lost_queued_recovered_count == 1
        snap = worker_metrics.snapshot()
        assert snap["counters"]["reaper_stale_reaped_total"] == 1
        assert snap["counters"]["reaper_lost_queued_reaped_total"] == 1
        assert snap["counters"]["reaper_lost_queued_failed_total"] == 1

    @pytest.mark.asyncio
    async def test_worker_process_job_delivery_records_outcomes(self):
        job_id = uuid.uuid4()
        inst_id = uuid.uuid4()
        attempt_id = uuid.uuid4()
        token = uuid.uuid4()
        fake_redis = _FakeRedis()

        async def _ok_handler(ctx):
            await asyncio.sleep(0.002)
            return {"ok": True}

        async def _fatal_handler(ctx):
            raise NonRetryableJobError("invalid input")

        job_registry.register("obs.unit.ok", _ok_handler, max_attempts=3)
        job_registry.register("obs.unit.fatal", _fatal_handler, max_attempts=3)

        ok_claim = MagicMock()
        ok_claim.fetchone.return_value = SimpleNamespace(
            job_id=job_id,
            institution_id=inst_id,
            job_type="obs.unit.ok",
            payload={},
            attempt_number=1,
            attempt_id=attempt_id,
        )
        ok_factory, _ = _make_session_factory([MagicMock(), ok_claim, MagicMock(), MagicMock(), MagicMock(), MagicMock()])
        # Wait: daemon_tenant_session_scope runs set_config statements before handler & finish queries.
        # Use patch on daemon_tenant_session_scope for clean unit isolation:
        tenant_session = AsyncMock()
        scope_cm = MagicMock()
        scope_cm.__aenter__ = AsyncMock(return_value=tenant_session)
        scope_cm.__aexit__ = AsyncMock(return_value=False)

        claim_only_factory, _ = _make_session_factory([ok_claim])
        with patch("app.jobs.worker.daemon_tenant_session_scope", return_value=scope_cm):
            outcome = await process_job_delivery(
                session_factory=claim_only_factory,
                job_id=job_id,
                dispatch_token=token,
                worker_id="w-1",
                heartbeat_interval=10,
                redis_client=fake_redis,
            )
        assert outcome == "completed"

        fatal_claim = MagicMock()
        fatal_claim.fetchone.return_value = SimpleNamespace(
            job_id=uuid.uuid4(),
            institution_id=inst_id,
            job_type="obs.unit.fatal",
            payload={},
            attempt_number=1,
            attempt_id=uuid.uuid4(),
        )
        tenant_session.execute = AsyncMock(
            side_effect=[
                MagicMock(),  # _FAIL_ATTEMPT_SQL
                MagicMock(fetchone=MagicMock(return_value=SimpleNamespace(max_attempts=3, backoff_base_seconds=10))),
                MagicMock(),  # _FAIL_JOB_TERMINAL_SQL
            ]
        )
        fatal_factory, _ = _make_session_factory([fatal_claim])
        with patch("app.jobs.worker.daemon_tenant_session_scope", return_value=scope_cm):
            fail_outcome = await process_job_delivery(
                session_factory=fatal_factory,
                job_id=uuid.uuid4(),
                dispatch_token=uuid.uuid4(),
                worker_id="w-1",
                heartbeat_interval=10,
                redis_client=fake_redis,
            )
        assert fail_outcome == "failed"

        snap = worker_metrics.snapshot()
        assert snap["counters"]["worker_completed_total"] == 1
        assert snap["counters"]["worker_failed_total"] == 1
        assert snap["by_job_type"]["obs.unit.ok"]["completed"] == 1
        assert snap["by_job_type"]["obs.unit.fatal"]["failed"] == 1


class TestHealthProbeAndObservabilityEndpoints:
    @pytest.mark.asyncio
    async def test_build_worker_health_report_statuses_and_prometheus_output(self):
        fake_redis = _FakeRedis()
        fake_redis.zsets["arq:queue"] = 7
        for role in ("dispatcher", "worker", "reaper"):
            await publish_daemon_heartbeat(fake_redis, role=role, instance_id=f"{role}-1", status="healthy")

        payload, code = await build_worker_health_report(
            fake_redis,
            redis_reachable=True,
            redis_latency_ms=1.2,
            require_daemons=True,
        )
        assert code == 200
        assert payload["status"] == "ok"
        assert payload["queue"]["depth"] == 7
        assert payload["daemons"]["worker"]["active_count"] == 1

        prom_text = render_prometheus_metrics(payload)
        assert 'eduintel_worker_queue_depth{queue="arq:queue"} 7' in prom_text
        assert 'eduintel_daemon_active_instances{role="reaper"} 1' in prom_text

        # Inject stale heartbeat (> 60s old) -> must degrade to 503
        stale_key = next(iter(fake_redis.kv))
        stale_obj = json.loads(fake_redis.kv[stale_key])
        stale_obj["last_heartbeat_at"] = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()
        fake_redis.kv[stale_key] = json.dumps(stale_obj)

        degraded_payload, degraded_code = await build_worker_health_report(
            fake_redis,
            redis_reachable=True,
            require_daemons=False,
        )
        assert degraded_code == 503
        assert degraded_payload["status"] == "degraded"
        assert "daemon_unhealthy_or_missing" in degraded_payload["reasons"]

        # Redis down -> 503
        down_payload, down_code = await build_worker_health_report(
            None,
            redis_reachable=False,
            require_daemons=False,
        )
        assert down_code == 503
        assert "redis_unreachable" in down_payload["reasons"]

    @pytest.mark.asyncio
    async def test_health_workers_http_endpoint(self):
        fake_redis = _FakeRedis()
        await publish_daemon_heartbeat(fake_redis, role="dispatcher", instance_id="d-1", status="healthy")

        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=fake_redis)
        cm.__aexit__ = AsyncMock(return_value=False)

        with (
            patch("app.core.redis.redis_manager.check_health", new=AsyncMock(return_value={"reachable": True, "latency_ms": 0.9})),
            patch("app.core.redis.redis_manager.client_context", return_value=cm),
        ):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                ok_resp = await client.get("/health/workers")
                assert ok_resp.status_code == 200
                assert ok_resp.json()["daemons"]["dispatcher"]["active_count"] == 1

                strict_resp = await client.get("/health/workers?require_daemons=true")
                assert strict_resp.status_code == 503

    @pytest.mark.asyncio
    async def test_observability_jobs_summary_rbac_and_schema(self):
        inst_id = uuid.uuid4()
        student = SimpleNamespace(id=uuid.uuid4(), role="student", institution_id=inst_id, is_active=True)

        app.dependency_overrides[get_current_user] = lambda: student
        app.dependency_overrides[get_tenant_context] = lambda: TenantContext(
            institution_id=inst_id,
            user_id=student.id,
            role="student",
        )
        app.dependency_overrides[get_tenant_db] = lambda: AsyncMock()
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                forbidden_resp = await client.get("/observability/jobs/summary")
                assert forbidden_resp.status_code == 403
        finally:
            app.dependency_overrides.clear()

        admin = SimpleNamespace(id=uuid.uuid4(), role="admin", institution_id=inst_id, is_active=True)
        mock_summary = {
            "since_hours": 24,
            "active_backlog": 2,
            "status_counts": {s.value: 0 for s in JobStatus},
            "total_jobs_in_window": 5,
            "completed_count": 4,
            "failed_count": 1,
            "retrying_count": 0,
            "cancelled_count": 0,
            "success_rate": 0.8,
            "failure_rate": 0.2,
            "avg_attempts_per_job": 1.2,
            "queue_wait_ms": {"avg_ms": 120.5, "p95_ms": 250.0, "max_ms": 300.0},
            "dispatch_lag_ms": {"avg_ms": 25.0, "p95_ms": 40.0, "max_ms": 45.0},
            "execution_duration_ms": {"avg_ms": 410.0, "p95_ms": 900.0, "max_ms": 950.0},
            "by_job_type": [
                {
                    "job_type": "rag.ingest_study_material",
                    "total_jobs": 5,
                    "completed_count": 4,
                    "failed_count": 1,
                    "retrying_count": 0,
                    "avg_execution_ms": 410.0,
                }
            ],
            "recent_dlq": [
                {
                    "id": uuid.uuid4(),
                    "job_type": "rag.ingest_study_material",
                    "attempt_count": 3,
                    "max_attempts": 3,
                    "error_summary": "RuntimeError: parse failed",
                    "failed_at": datetime.now(UTC),
                    "created_at": datetime.now(UTC),
                }
            ],
        }
        app.dependency_overrides[get_current_user] = lambda: admin
        app.dependency_overrides[get_tenant_context] = lambda: TenantContext(
            institution_id=inst_id,
            user_id=admin.id,
            role="admin",
        )
        app.dependency_overrides[get_tenant_db] = lambda: AsyncMock()
        try:
            with patch(
                "app.observability.router.get_job_observability_summary",
                new=AsyncMock(return_value=mock_summary),
            ):
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as client:
                    ok_resp = await client.get("/observability/jobs/summary?since_hours=48&dlq_limit=5")
                    assert ok_resp.status_code == 200
                    data = ok_resp.json()
                    assert data["success_rate"] == 0.8
                    assert data["queue_wait_ms"]["p95_ms"] == 250.0
                    assert "payload" not in data["recent_dlq"][0]
        finally:
            app.dependency_overrides.clear()

    def test_cli_probe_exit_codes(self):
        with patch("app.jobs.telemetry.check_role_health_cli", new=AsyncMock(return_value=True)):
            assert telemetry_cli_main(["--check-role", "worker"]) == 0
        with patch("app.jobs.telemetry.check_role_health_cli", new=AsyncMock(return_value=False)):
            assert telemetry_cli_main(["--check-role", "reaper"]) == 1
