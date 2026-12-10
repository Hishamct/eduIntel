"""
backend/tests/jobs/test_worker_observability_live.py

Live Docker PostgreSQL 16 + Redis Integration Tests for Phase 6 Step 6.6:
1. End-to-end enqueue -> OutboxDispatcher -> ARQ Worker -> JobReaper pipeline
   emitting live Redis TTL-bounded daemon heartbeats & telemetry counters.
2. Live `/health/workers?require_daemons=true` HTTP 200 verification and
   simulated crashed/stale daemon HTTP 503 degradation detection.
3. Live `/observability/jobs/summary` latency/throughput/DLQ SQL aggregation
   scoped strictly by `FORCE ROW LEVEL SECURITY` (`get_tenant_db`) with
   verified cross-tenant isolation and zero payload/PII exposure.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
import redis.asyncio as aioredis
from httpx import ASGITransport, AsyncClient
from redis.asyncio.connection import ConnectionPool
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.redis import mask_redis_url, redis_manager
from app.core.tenant import TenantContext, get_tenant_context, get_tenant_db
from app.institutions.models import Institution, InstitutionMembership
from app.jobs.dispatcher import OutboxDispatcher
from app.jobs.reaper import JobReaper
from app.jobs.registry import NonRetryableJobError, job_registry
from app.jobs.service import enqueue_job
from app.jobs.telemetry import (
    check_role_health_cli,
    clear_daemon_heartbeat,
    heartbeat_redis_key,
    publish_daemon_heartbeat,
    worker_metrics,
)
from app.jobs.worker import process_job_delivery
from app.main import app
from app.users.dependencies import get_current_user
from app.users.models import User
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
    engine = create_async_engine(url, future=True, poolclass=NullPool)
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    try:
        yield factory
    finally:
        await engine.dispose()


async def _require_live_redis() -> aioredis.Redis:
    redis_url = getattr(settings, "REDIS_URL", "redis://localhost:6379/0")
    try:
        pool = ConnectionPool.from_url(redis_url, max_connections=5, socket_timeout=1.5, socket_connect_timeout=1.5)
        client = aioredis.Redis(connection_pool=pool)
        await asyncio.wait_for(client.ping(), timeout=1.5)
        await client.aclose()
        await pool.disconnect()
    except Exception as exc:
        pytest.skip(f"Live Redis unavailable at {mask_redis_url(redis_url)} ({type(exc).__name__})")
    await redis_manager.initialize()
    assert redis_manager.is_reachable is True
    return await redis_manager.get_client()


class _ArqCompatibleQueueAdapter:
    """Wraps `redis.asyncio.Redis` with minimal `enqueue_job` and pass-through hash/kv calls."""

    def __init__(self, redis_client: aioredis.Redis) -> None:
        self._client = redis_client

    async def enqueue_job(self, func_name: str, **kwargs):
        queue_name = kwargs.get("_queue_name", settings.JOB_DEFAULT_QUEUE_NAME)
        member = f"{func_name}:{kwargs.get('_job_id', uuid.uuid4())}"
        await self._client.zadd(queue_name, {member: float(datetime.now(UTC).timestamp())})
        return member

    def __getattr__(self, name: str):
        return getattr(self._client, name)


@asynccontextmanager
async def _isolated_dual_tenant_fixture():
    """Creates two isolated institutions + admins and removes all job/user rows afterwards."""
    inst_a = uuid.uuid4()
    inst_b = uuid.uuid4()
    admin_a_id = uuid.uuid4()
    admin_b_id = uuid.uuid4()

    mig_url = os.getenv("MIGRATION_DATABASE_URL") or TEST_DATABASE_URL
    assert_safe_test_database(mig_url)
    mig_engine = create_async_engine(mig_url, future=True, poolclass=NullPool)
    mig_factory = async_sessionmaker(bind=mig_engine, class_=AsyncSession, expire_on_commit=False)

    async with mig_factory() as s:
        async with s.begin():
            s.add_all(
                [
                    Institution(id=inst_a, name=f"Obs A {inst_a.hex[:6]}", slug=f"obs-a-{inst_a.hex[:8]}", is_active=True),
                    Institution(id=inst_b, name=f"Obs B {inst_b.hex[:6]}", slug=f"obs-b-{inst_b.hex[:8]}", is_active=True),
                    User(
                        id=admin_a_id,
                        email=f"admin-a-{inst_a.hex[:8]}@example.test",
                        hashed_password="x",
                        role="admin",
                        name="Admin A",
                        is_active=True,
                    ),
                    User(
                        id=admin_b_id,
                        email=f"admin-b-{inst_b.hex[:8]}@example.test",
                        hashed_password="x",
                        role="admin",
                        name="Admin B",
                        is_active=True,
                    ),
                    InstitutionMembership(institution_id=inst_a, user_id=admin_a_id, role="admin", status="active"),
                    InstitutionMembership(institution_id=inst_b, user_id=admin_b_id, role="admin", status="active"),
                ]
            )

    try:
        yield inst_a, admin_a_id, inst_b, admin_b_id
    finally:
        async with mig_factory() as s:
            async with s.begin():
                await s.execute(
                    text("DELETE FROM public.job_attempts WHERE institution_id IN (:a, :b)"),
                    {"a": inst_a, "b": inst_b},
                )
                await s.execute(
                    text("DELETE FROM public.job_outbox WHERE institution_id IN (:a, :b)"),
                    {"a": inst_a, "b": inst_b},
                )
                await s.execute(
                    text("DELETE FROM public.background_jobs WHERE institution_id IN (:a, :b)"),
                    {"a": inst_a, "b": inst_b},
                )
                await s.execute(
                    text("DELETE FROM public.institution_memberships WHERE institution_id IN (:a, :b)"),
                    {"a": inst_a, "b": inst_b},
                )
                await s.execute(
                    text("DELETE FROM public.users WHERE id IN (:ua, :ub)"),
                    {"ua": admin_a_id, "ub": admin_b_id},
                )
                await s.execute(
                    text("DELETE FROM public.institutions WHERE id IN (:a, :b)"),
                    {"a": inst_a, "b": inst_b},
                )
        await mig_engine.dispose()


@pytest.mark.asyncio
async def test_live_worker_observability_pipeline_and_rls_summary():
    worker_metrics.reset()
    redis_client = await _require_live_redis()

    test_queue = f"arq:test:obs:{uuid.uuid4().hex[:8]}"
    disp_id = f"disp-live-{uuid.uuid4().hex[:6]}"
    worker_id = f"work-live-{uuid.uuid4().hex[:6]}"
    reaper_id = f"reap-live-{uuid.uuid4().hex[:6]}"

    async def _live_ok(ctx):
        await asyncio.sleep(0.01)
        return {"processed": True}

    async def _live_fatal(ctx):
        raise NonRetryableJobError("simulated dlq terminal error")

    job_registry.register("obs.live.ok", _live_ok, max_attempts=3)
    job_registry.register("obs.live.fatal", _live_fatal, max_attempts=3)

    async with (
        _isolated_dual_tenant_fixture() as (inst_a, admin_a_id, inst_b, admin_b_id),
        _role_session_factory("eduintel_app", "TEST_DATABASE_URL") as app_factory,
        _role_session_factory("eduintel_dispatcher", "DISPATCHER_DATABASE_URL") as disp_factory,
        _role_session_factory("eduintel_worker", "WORKER_DATABASE_URL") as worker_factory,
        _role_session_factory("eduintel_reaper", "REAPER_DATABASE_URL") as reaper_factory,
    ):
        try:
            # 1. Enqueue 2 jobs for Tenant A (1 succeeds, 1 goes to DLQ) + 1 job for Tenant B
            async with app_factory() as s:
                async with s.begin():
                    await s.execute(text("SELECT set_config('app.current_institution_id', :i, true)"), {"i": str(inst_a)})
                    job_a_ok = await enqueue_job(s, institution_id=inst_a, job_type="obs.live.ok", payload={"n": 1})
                    job_a_dlq = await enqueue_job(
                        s,
                        institution_id=inst_a,
                        job_type="obs.live.fatal",
                        payload={"secret_token": "super-sensitive-payload-token"},
                    )
                async with s.begin():
                    await s.execute(text("SELECT set_config('app.current_institution_id', :i, true)"), {"i": str(inst_b)})
                    job_b_ok = await enqueue_job(s, institution_id=inst_b, job_type="obs.live.ok", payload={"n": 2})

            # 2. Dispatch all ready rows via OutboxDispatcher with live Redis adapter
            queue_adapter = _ArqCompatibleQueueAdapter(redis_client)
            dispatcher = OutboxDispatcher(
                session_factory=disp_factory,
                redis_pool=queue_adapter,
                queue_name=test_queue,
                instance_id=disp_id,
            )
            claimed_batch = await dispatcher.run_once()
            assert claimed_batch >= 3

            # Fetch committed dispatch_tokens from eduintel_app per tenant to invoke worker delivery directly
            tokens = {}
            for inst, jid in ((inst_a, job_a_ok.id), (inst_a, job_a_dlq.id), (inst_b, job_b_ok.id)):
                async with app_factory() as s:
                    async with s.begin():
                        await s.execute(
                            text("SELECT set_config('app.current_institution_id', :i, true)"),
                            {"i": str(inst)},
                        )
                        tok = (
                            await s.execute(
                                text("SELECT dispatch_token FROM public.background_jobs WHERE id = :j"),
                                {"j": jid},
                            )
                        ).scalar_one()
                        tokens[jid] = tok

            # 3. Execute Worker deliveries & publish worker daemon heartbeat
            await publish_daemon_heartbeat(
                redis_client,
                role="worker",
                instance_id=worker_id,
                status="healthy",
                detail={"queue": test_queue},
            )
            assert (
                await process_job_delivery(
                    session_factory=worker_factory,
                    job_id=job_a_ok.id,
                    dispatch_token=tokens[job_a_ok.id],
                    worker_id=worker_id,
                    redis_client=redis_client,
                )
                == "completed"
            )
            assert (
                await process_job_delivery(
                    session_factory=worker_factory,
                    job_id=job_a_dlq.id,
                    dispatch_token=tokens[job_a_dlq.id],
                    worker_id=worker_id,
                    redis_client=redis_client,
                )
                == "failed"
            )
            assert (
                await process_job_delivery(
                    session_factory=worker_factory,
                    job_id=job_b_ok.id,
                    dispatch_token=tokens[job_b_ok.id],
                    worker_id=worker_id,
                    redis_client=redis_client,
                )
                == "completed"
            )

            # 4. Run JobReaper with live Redis telemetry
            reaper = JobReaper(session_factory=reaper_factory, redis_client=redis_client, instance_id=reaper_id)
            await reaper.run_once()

            # Verify finite TTLs on all three Redis daemon heartbeats & CLI probe
            for role, iid in (("dispatcher", disp_id), ("worker", worker_id), ("reaper", reaper_id)):
                ttl = await redis_client.ttl(heartbeat_redis_key(role, iid))
                assert 0 < ttl <= settings.WORKER_HEALTH_HEARTBEAT_TTL_SECONDS
                assert await check_role_health_cli(role) is True

            # 5. Live `/health/workers?require_daemons=true` -> 200 healthy
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                hw_resp = await client.get("/health/workers?require_daemons=true")
                assert hw_resp.status_code == 200
                hw = hw_resp.json()
                assert hw["status"] == "ok"
                assert hw["daemons"]["dispatcher"]["active_count"] >= 1
                assert hw["daemons"]["worker"]["active_count"] >= 1
                assert hw["daemons"]["reaper"]["active_count"] >= 1
                assert hw["metrics"]["counters"]["worker_completed_total"] >= 2
                assert hw["metrics"]["counters"]["worker_failed_total"] >= 1

                # Simulate dead/stalled daemon heartbeat -> `/health/workers` degrades to 503
                worker_hb_key = heartbeat_redis_key("worker", worker_id)
                raw_hb = json.loads((await redis_client.get(worker_hb_key)).decode("utf-8"))
                raw_hb["last_heartbeat_at"] = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()
                await redis_client.setex(worker_hb_key, 30, json.dumps(raw_hb))

                degraded_resp = await client.get("/health/workers")
                assert degraded_resp.status_code == 503
                assert degraded_resp.json()["status"] == "degraded"

            # 6. Live `/observability/jobs/summary` with strict tenant RLS isolation
            async def _tenant_a_db():
                async with app_factory() as s:
                    async with s.begin():
                        await s.execute(
                            text("SELECT set_config('app.current_institution_id', :i, true)"),
                            {"i": str(inst_a)},
                        )
                        yield s

            async def _tenant_b_db():
                async with app_factory() as s:
                    async with s.begin():
                        await s.execute(
                            text("SELECT set_config('app.current_institution_id', :i, true)"),
                            {"i": str(inst_b)},
                        )
                        yield s

            app.dependency_overrides[get_current_user] = lambda: type(
                "U", (), {"id": admin_a_id, "role": "admin", "institution_id": inst_a, "is_active": True}
            )()
            app.dependency_overrides[get_tenant_context] = lambda: TenantContext(
                institution_id=inst_a, user_id=admin_a_id, role="admin"
            )
            app.dependency_overrides[get_tenant_db] = _tenant_a_db

            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                sum_a_resp = await client.get("/observability/jobs/summary")
                assert sum_a_resp.status_code == 200
                sum_a = sum_a_resp.json()
                assert sum_a["total_jobs_in_window"] == 2
                assert sum_a["completed_count"] == 1
                assert sum_a["failed_count"] == 1
                assert sum_a["success_rate"] == 0.5
                assert sum_a["failure_rate"] == 0.5
                assert sum_a["queue_wait_ms"]["avg_ms"] is not None
                assert sum_a["execution_duration_ms"]["avg_ms"] is not None
                assert len(sum_a["recent_dlq"]) == 1
                assert sum_a["recent_dlq"][0]["id"] == str(job_a_dlq.id)
                assert "super-sensitive-payload-token" not in json.dumps(sum_a)

            app.dependency_overrides[get_current_user] = lambda: type(
                "U", (), {"id": admin_b_id, "role": "admin", "institution_id": inst_b, "is_active": True}
            )()
            app.dependency_overrides[get_tenant_context] = lambda: TenantContext(
                institution_id=inst_b, user_id=admin_b_id, role="admin"
            )
            app.dependency_overrides[get_tenant_db] = _tenant_b_db

            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                sum_b_resp = await client.get("/observability/jobs/summary")
                assert sum_b_resp.status_code == 200
                sum_b = sum_b_resp.json()
                assert sum_b["total_jobs_in_window"] == 1
                assert sum_b["completed_count"] == 1
                assert sum_b["failed_count"] == 0
                assert sum_b["recent_dlq"] == []
        finally:
            app.dependency_overrides.clear()
            await clear_daemon_heartbeat(redis_client, role="dispatcher", instance_id=disp_id)
            await clear_daemon_heartbeat(redis_client, role="worker", instance_id=worker_id)
            await clear_daemon_heartbeat(redis_client, role="reaper", instance_id=reaper_id)
            await redis_client.delete(test_queue)
