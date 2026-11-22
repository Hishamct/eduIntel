"""
backend/tests/jobs/test_jobs_unit.py

Hermetic unit tests for Phase 6 Step 6.2 (Background Task Worker Engine):
- JobRegistry validation & registration.
- Daemon DB URL fail-closed production policy vs dev fallback.
- OutboxDispatcher claim -> zero-trust Redis publish -> dual-key ack & partial failure safety.
- Worker execution lifecycle (completion, retry backoff scheduling, NonRetryableJobError, stale ignore).
- JobReaper sweep orchestration.
- /jobs/{job_id} and /jobs/{job_id}/cancel FastAPI endpoint authorization & conflict handling.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.tenant import TenantContext, get_tenant_context, get_tenant_db
from app.jobs.db import resolve_daemon_database_url
from app.jobs.dispatcher import ClaimedOutboxItem, OutboxDispatcher
from app.jobs.models import JobStatus
from app.jobs.reaper import JobReaper
from app.jobs.registry import JobRegistry, NonRetryableJobError, job_registry
from app.jobs.service import JobNotCancellableError
from app.jobs.worker import execute_background_job, process_job_delivery
from app.main import app


@pytest.fixture(scope="session", autouse=True)
def verify_and_prepare_test_database():
    """Overrides DB session setup for offline unit tests."""
    pass


def _make_session_factory(execute_side_effects):
    """Builds a minimal async_sessionmaker mock yielding sequential execute results."""
    session = AsyncMock()
    session.execute = AsyncMock(side_effect=execute_side_effects)

    begin_cm = MagicMock()
    begin_cm.__aenter__ = AsyncMock(return_value=session)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)

    session_cm = MagicMock()
    session_cm.__aenter__ = AsyncMock(return_value=session)
    session_cm.__aexit__ = AsyncMock(return_value=False)

    factory = MagicMock(return_value=session_cm)
    return factory, session


class TestJobRegistryAndConfig:
    def test_registry_register_and_lookup(self):
        reg = JobRegistry()

        async def _sample(ctx):
            return {"ok": True}

        defn = reg.register("reports.email", _sample, max_attempts=5, timeout_seconds=120, backoff_base_seconds=15)
        assert defn.job_type == "reports.email"
        assert defn.max_attempts == 5
        assert reg.get("reports.email") is defn
        assert reg.registered_types() == ("reports.email",)

    def test_registry_rejects_sync_handler(self):
        reg = JobRegistry()
        with pytest.raises(TypeError, match="async coroutine"):
            reg.register("bad.sync", lambda ctx: None)  # type: ignore[arg-type]

    def test_resolve_daemon_database_url_production_fail_closed(self):
        with patch("app.jobs.db.settings") as mock_settings:
            mock_settings.is_production = True
            with pytest.raises(RuntimeError, match="eduintel_dispatcher"):
                resolve_daemon_database_url(None, daemon_name="eduintel_dispatcher")

            assert (
                resolve_daemon_database_url("postgresql+asyncpg://u:p@db/app", daemon_name="eduintel_dispatcher")
                == "postgresql+asyncpg://u:p@db/app"
            )

    def test_resolve_daemon_database_url_dev_fallback(self):
        with patch("app.jobs.db.settings") as mock_settings:
            mock_settings.is_production = False
            mock_settings.DATABASE_URL = "postgresql+asyncpg://eduintel:dev@localhost:5432/eduintel"
            assert (
                resolve_daemon_database_url(None, daemon_name="eduintel_worker")
                == "postgresql+asyncpg://eduintel:dev@localhost:5432/eduintel"
            )


class TestOutboxDispatcherUnit:
    async def test_dispatcher_zero_trust_payload_and_ack(self):
        job_id = uuid.uuid4()
        inst_id = uuid.uuid4()
        dispatch_token = uuid.uuid4()

        claim_result = MagicMock()
        claim_result.fetchall.return_value = [
            SimpleNamespace(
                outbox_id=42,
                job_id=job_id,
                institution_id=inst_id,
                queue_name="default",
                payload={"secret": "must-not-go-to-redis"},
                dispatch_token=dispatch_token,
                dispatch_generation=1,
            )
        ]
        ack_result = MagicMock()
        ack_result.fetchall.return_value = [SimpleNamespace(outbox_id=42, job_id=job_id)]

        factory, session = _make_session_factory([claim_result, ack_result])
        redis_pool = MagicMock()
        redis_pool.enqueue_job = AsyncMock(return_value=MagicMock())

        dispatcher = OutboxDispatcher(session_factory=factory, redis_pool=redis_pool, queue_name="arq:queue")
        acked = await dispatcher.run_once()

        assert acked == 1
        redis_pool.enqueue_job.assert_awaited_once()
        call_kwargs = redis_pool.enqueue_job.await_args.kwargs
        assert call_kwargs["job_id"] == str(job_id)
        assert call_kwargs["dispatch_token"] == str(dispatch_token)
        assert call_kwargs["dispatch_generation"] == 1
        assert call_kwargs["_job_id"] == f"{job_id}:1"
        assert call_kwargs["_queue_name"] == "arq:queue"
        assert "payload" not in call_kwargs
        assert "institution_id" not in call_kwargs
        assert session.execute.await_count == 2

    async def test_dispatcher_skips_ack_when_redis_enqueue_fails(self):
        job1, tok1 = uuid.uuid4(), uuid.uuid4()
        job2, tok2 = uuid.uuid4(), uuid.uuid4()
        inst_id = uuid.uuid4()

        claim_result = MagicMock()
        claim_result.fetchall.return_value = [
            SimpleNamespace(
                outbox_id=10,
                job_id=job1,
                institution_id=inst_id,
                queue_name="default",
                payload={},
                dispatch_token=tok1,
                dispatch_generation=1,
            ),
            SimpleNamespace(
                outbox_id=11,
                job_id=job2,
                institution_id=inst_id,
                queue_name="default",
                payload={},
                dispatch_token=tok2,
                dispatch_generation=1,
            ),
        ]
        ack_result = MagicMock()
        ack_result.fetchall.return_value = [SimpleNamespace(outbox_id=10, job_id=job1)]

        factory, session = _make_session_factory([claim_result, ack_result])
        redis_pool = MagicMock()
        redis_pool.enqueue_job = AsyncMock(side_effect=[MagicMock(), RedisConnectionError("redis down")])

        dispatcher = OutboxDispatcher(session_factory=factory, redis_pool=redis_pool)
        acked = await dispatcher.run_once()

        assert acked == 1
        ack_call_params = session.execute.await_args_list[1].args[1]
        assert ack_call_params["outbox_ids"] == [10]
        assert ack_call_params["dispatch_tokens"] == [tok1]

    async def test_dispatcher_all_redis_failures_never_acks(self):
        factory, session = _make_session_factory([])
        dispatcher = OutboxDispatcher(session_factory=factory, redis_pool=MagicMock())
        dispatcher.claim_batch = AsyncMock(
            return_value=[
                ClaimedOutboxItem(
                    outbox_id=99,
                    job_id=uuid.uuid4(),
                    dispatch_token=uuid.uuid4(),
                    dispatch_generation=2,
                )
            ]
        )
        dispatcher.publish_batch = AsyncMock(return_value=[])
        dispatcher.acknowledge_batch = AsyncMock()

        assert await dispatcher.run_once() == 0
        dispatcher.acknowledge_batch.assert_not_awaited()


class TestWorkerAndReaperUnit:
    async def test_worker_ignores_stale_or_cancelled_claim(self):
        resolve_res = MagicMock()
        resolve_res.fetchone.return_value = None
        factory, _ = _make_session_factory([resolve_res])

        outcome = await process_job_delivery(
            session_factory=factory,
            job_id=uuid.uuid4(),
            dispatch_token=uuid.uuid4(),
            worker_id="worker-test-1",
        )
        assert outcome == "ignored"

    async def test_worker_completes_registered_job(self):
        job_id = uuid.uuid4()
        inst_id = uuid.uuid4()
        attempt_id = uuid.uuid4()

        resolve_res = MagicMock()
        resolve_res.fetchone.return_value = SimpleNamespace(
            job_id=job_id,
            institution_id=inst_id,
            job_type="system.noop",
            payload={"echo": "hello"},
            attempt_number=1,
            attempt_id=attempt_id,
        )
        # Sequentially handles: fn_resolve_and_claim_job, handler set_config, finish set_config, attempt update, job update
        factory, _ = _make_session_factory(
            [resolve_res, MagicMock(), MagicMock(), MagicMock(), MagicMock()]
        )

        outcome = await process_job_delivery(
            session_factory=factory,
            job_id=job_id,
            dispatch_token=uuid.uuid4(),
            worker_id="worker-test-1",
            heartbeat_interval=60,
        )
        assert outcome == "completed"

    async def test_worker_schedules_retry_on_transient_error(self):
        job_id = uuid.uuid4()
        inst_id = uuid.uuid4()
        attempt_id = uuid.uuid4()

        async def _flaky(ctx):
            raise RuntimeError("transient upstream failure")

        job_registry.register("unit.flaky", _flaky, max_attempts=3, timeout_seconds=10, backoff_base_seconds=5)

        resolve_res = MagicMock()
        resolve_res.fetchone.return_value = SimpleNamespace(
            job_id=job_id,
            institution_id=inst_id,
            job_type="unit.flaky",
            payload={"k": "v"},
            attempt_number=1,
            attempt_id=attempt_id,
        )
        limits_res = MagicMock()
        limits_res.fetchone.return_value = SimpleNamespace(max_attempts=3, backoff_base_seconds=5)
        retry_res = MagicMock()
        retry_res.fetchone.return_value = SimpleNamespace(
            queue_name="default",
            payload={"k": "v"},
            max_attempts=3,
            backoff_base_seconds=5,
        )

        factory, _ = _make_session_factory(
            [
                resolve_res,
                MagicMock(),  # handler tenant set_config
                MagicMock(),  # fail tenant set_config
                MagicMock(),  # fail_attempt
                limits_res,   # fetch limits
                retry_res,    # schedule_retry_job
                MagicMock(),  # upsert_retry_outbox
            ]
        )

        outcome = await process_job_delivery(
            session_factory=factory,
            job_id=job_id,
            dispatch_token=uuid.uuid4(),
            worker_id="worker-test-1",
            heartbeat_interval=60,
        )
        assert outcome == "retrying"

    async def test_worker_marks_terminal_on_non_retryable_error(self):
        job_id = uuid.uuid4()
        inst_id = uuid.uuid4()
        attempt_id = uuid.uuid4()

        async def _permanent(ctx):
            raise NonRetryableJobError("invalid payload schema")

        job_registry.register("unit.permanent", _permanent, max_attempts=3, timeout_seconds=10)

        resolve_res = MagicMock()
        resolve_res.fetchone.return_value = SimpleNamespace(
            job_id=job_id,
            institution_id=inst_id,
            job_type="unit.permanent",
            payload={},
            attempt_number=1,
            attempt_id=attempt_id,
        )
        limits_res = MagicMock()
        limits_res.fetchone.return_value = SimpleNamespace(max_attempts=3, backoff_base_seconds=5)

        factory, _ = _make_session_factory(
            [
                resolve_res,
                MagicMock(),
                MagicMock(),
                MagicMock(),
                limits_res,
                MagicMock(),  # fail_job_terminal
            ]
        )

        outcome = await process_job_delivery(
            session_factory=factory,
            job_id=job_id,
            dispatch_token=uuid.uuid4(),
            worker_id="worker-test-1",
            heartbeat_interval=60,
        )
        assert outcome == "failed"

    async def test_arq_entrypoint_rejects_malformed_uuids(self):
        res = await execute_background_job(
            {"session_factory": MagicMock()},
            job_id="not-a-uuid",
            dispatch_token="also-bad",
            dispatch_generation=1,
        )
        assert res == "ignored"

    async def test_reaper_run_once_aggregates_counts(self):
        stale_res = MagicMock()
        stale_res.fetchall.return_value = [SimpleNamespace(reaped_job_id=uuid.uuid4())]
        lost_res = MagicMock()
        lost_res.fetchall.return_value = [
            SimpleNamespace(recovered_job_id=uuid.uuid4()),
            SimpleNamespace(recovered_job_id=uuid.uuid4()),
        ]
        factory, _ = _make_session_factory([stale_res, lost_res])
        reaper = JobReaper(session_factory=factory)
        result = await reaper.run_once()
        assert result.stale_reaped_count == 1
        assert result.lost_queued_recovered_count == 2


class TestJobsApiAuthorizationUnit:
    async def test_student_cannot_view_other_users_job(self):
        inst_id = uuid.uuid4()
        student_user_id = uuid.uuid4()
        other_user_id = uuid.uuid4()
        job_id = uuid.uuid4()
        now = datetime.now(UTC)

        fake_job = SimpleNamespace(
            id=job_id,
            institution_id=inst_id,
            job_type="system.noop",
            queue_name="default",
            status=JobStatus.PENDING.value,
            attempt_count=0,
            max_attempts=3,
            dispatch_generation=0,
            next_retry_at=None,
            queued_at=None,
            started_at=None,
            completed_at=None,
            failed_at=None,
            error_summary=None,
            result_summary=None,
            created_by_user_id=other_user_id,
            created_at=now,
            updated_at=now,
            attempts=[],
        )

        app.dependency_overrides[get_tenant_context] = lambda: TenantContext(
            institution_id=inst_id,
            user_id=student_user_id,
            role="student",
        )
        app.dependency_overrides[get_tenant_db] = lambda: AsyncMock()

        try:
            with patch("app.jobs.router.get_job_status", new=AsyncMock(return_value=fake_job)):
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as client:
                    resp = await client.get(f"/jobs/{job_id}")
                    assert resp.status_code == 403
        finally:
            app.dependency_overrides.clear()

    async def test_student_can_view_own_job_and_conflict_on_processing_cancel(self):
        inst_id = uuid.uuid4()
        student_user_id = uuid.uuid4()
        job_id = uuid.uuid4()
        now = datetime.now(UTC)

        fake_job = SimpleNamespace(
            id=job_id,
            institution_id=inst_id,
            job_type="system.noop",
            queue_name="default",
            status=JobStatus.PROCESSING.value,
            attempt_count=1,
            max_attempts=3,
            dispatch_generation=1,
            next_retry_at=None,
            queued_at=now,
            started_at=now,
            completed_at=None,
            failed_at=None,
            error_summary=None,
            result_summary=None,
            created_by_user_id=student_user_id,
            created_at=now,
            updated_at=now,
            attempts=[],
        )

        app.dependency_overrides[get_tenant_context] = lambda: TenantContext(
            institution_id=inst_id,
            user_id=student_user_id,
            role="student",
        )
        app.dependency_overrides[get_tenant_db] = lambda: AsyncMock()

        try:
            with (
                patch("app.jobs.router.get_job_status", new=AsyncMock(return_value=fake_job)),
                patch(
                    "app.jobs.router.cancel_job",
                    new=AsyncMock(side_effect=JobNotCancellableError("Cannot cancel job in 'PROCESSING' state")),
                ),
            ):
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as client:
                    resp = await client.get(f"/jobs/{job_id}")
                    assert resp.status_code == 200
                    assert resp.json()["status"] == "PROCESSING"

                    cancel_resp = await client.post(f"/jobs/{job_id}/cancel")
                    assert cancel_resp.status_code == 409
        finally:
            app.dependency_overrides.clear()

    async def test_admin_can_inspect_and_cancel_job(self):
        inst_id = uuid.uuid4()
        admin_user_id = uuid.uuid4()
        job_id = uuid.uuid4()
        now = datetime.now(UTC)

        fake_job = SimpleNamespace(
            id=job_id,
            institution_id=inst_id,
            job_type="system.noop",
            queue_name="default",
            status=JobStatus.PENDING.value,
            attempt_count=0,
            max_attempts=3,
            dispatch_generation=0,
            next_retry_at=None,
            queued_at=None,
            started_at=None,
            completed_at=None,
            failed_at=None,
            error_summary=None,
            result_summary=None,
            created_by_user_id=uuid.uuid4(),
            created_at=now,
            updated_at=now,
            attempts=[],
        )
        cancelled_job = SimpleNamespace(**{**fake_job.__dict__, "status": JobStatus.CANCELLED.value})

        mock_db = AsyncMock()
        app.dependency_overrides[get_tenant_context] = lambda: TenantContext(
            institution_id=inst_id,
            user_id=admin_user_id,
            role="admin",
        )
        app.dependency_overrides[get_tenant_db] = lambda: mock_db

        try:
            with (
                patch("app.jobs.router.get_job_status", new=AsyncMock(return_value=fake_job)),
                patch("app.jobs.router.cancel_job", new=AsyncMock(return_value=(cancelled_job, False))),
            ):
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as client:
                    get_resp = await client.get(f"/jobs/{job_id}")
                    assert get_resp.status_code == 200
                    assert get_resp.json()["status"] == "PENDING"

                    cancel_resp = await client.post(f"/jobs/{job_id}/cancel")
                    assert cancel_resp.status_code == 200
                    assert cancel_resp.json()["cancelled"] is True
                    assert cancel_resp.json()["status"] == "CANCELLED"
        finally:
            app.dependency_overrides.clear()
