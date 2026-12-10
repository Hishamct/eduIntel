"""
backend/tests/jobs/test_jobs_pg_concurrency_and_privileges.py

Live PostgreSQL 16 Catalog Privilege & Concurrency Verification Suite (Phase 6 Step 6.2).
Validates against the migrated `eduintel_test` schema:
1. Catalog ACL audits (aclexplode PUBLIC fencing, pg_default_acl, sequence containment).
2. Recursive PostgreSQL 16 `set_option` role-membership graph & daemon role separation.
3. Failure Scenarios A through H across dispatcher, worker, reaper, and cancellation roles.
4. Cross-tenant Row-Level Security enforcement on job_tables.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from unittest.mock import MagicMock

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.institutions.models import Institution
from app.jobs.dispatcher import OutboxDispatcher
from app.jobs.models import JobStatus
from app.jobs.reaper import JobReaper
from app.jobs.registry import job_registry
from app.jobs.service import cancel_job, enqueue_job
from app.jobs.worker import process_job_delivery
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


@asynccontextmanager
async def _provision_isolated_institution():
    """Creates and cleans up a dedicated test institution across committed multi-role runs."""
    inst_id = uuid.uuid4()
    mig_url = os.getenv("MIGRATION_DATABASE_URL") or TEST_DATABASE_URL
    assert_safe_test_database(mig_url)
    mig_engine = create_async_engine(mig_url, future=True, poolclass=NullPool)
    mig_factory = async_sessionmaker(bind=mig_engine, class_=AsyncSession, expire_on_commit=False)

    async with mig_factory() as session:
        async with session.begin():
            session.add(
                Institution(
                    id=inst_id,
                    name=f"Job Test Inst {inst_id.hex[:8]}",
                    slug=f"job-test-{inst_id.hex[:8]}",
                    is_active=True,
                )
            )
    try:
        yield inst_id, mig_factory
    finally:
        async with mig_factory() as session:
            async with session.begin():
                await session.execute(
                    text("DELETE FROM public.job_attempts WHERE institution_id = :inst"),
                    {"inst": inst_id},
                )
                await session.execute(
                    text("DELETE FROM public.job_outbox WHERE institution_id = :inst"),
                    {"inst": inst_id},
                )
                await session.execute(
                    text("DELETE FROM public.background_jobs WHERE institution_id = :inst"),
                    {"inst": inst_id},
                )
                await session.execute(
                    text("DELETE FROM public.institutions WHERE id = :inst"),
                    {"inst": inst_id},
                )
        await mig_engine.dispose()


class TestPhase62CatalogPrivileges:
    async def test_public_pseudo_role_fenced_from_engine_functions_and_objects(self, db_connection):
        # 1. Verify PUBLIC has zero EXECUTE on all 5 SECURITY DEFINER engine functions via aclexplode
        fn_rows = (
            await db_connection.execute(
                text(
                    """
                    SELECT
                        p.proname AS function_name,
                        COALESCE(bool_or(a.grantee = 0 AND a.privilege_type = 'EXECUTE'), FALSE) AS public_has_execute
                    FROM pg_proc p
                    JOIN pg_namespace n ON n.oid = p.pronamespace
                    LEFT JOIN LATERAL aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) a ON TRUE
                    WHERE n.nspname = 'public'
                      AND p.proname IN (
                          'fn_claim_outbox_batch',
                          'fn_acknowledge_outbox_batch',
                          'fn_resolve_and_claim_job',
                          'fn_reap_stale_jobs_batch',
                          'fn_reap_lost_queued_jobs_batch'
                      )
                    GROUP BY p.proname
                    """
                )
            )
        ).fetchall()
        assert len(fn_rows) == 5
        assert all(not r.public_has_execute for r in fn_rows)

        # 2. Verify PUBLIC has zero privileges on job tables + job_outbox identity sequence
        obj_leaks = (
            await db_connection.execute(
                text(
                    """
                    WITH target_objects AS (
                        SELECT 'background_jobs'::name AS relname
                        UNION ALL SELECT 'job_outbox'::name
                        UNION ALL SELECT 'job_attempts'::name
                        UNION ALL
                        SELECT c.relname
                        FROM pg_class c
                        WHERE c.oid = COALESCE(pg_get_serial_sequence('public.job_outbox', 'id')::regclass, 0::oid)
                    )
                    SELECT c.relname, a.privilege_type
                    FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    JOIN target_objects t ON t.relname = c.relname
                    CROSS JOIN LATERAL aclexplode(
                        COALESCE(c.relacl, acldefault((CASE WHEN c.relkind = 'S' THEN 's' ELSE 'r' END)::"char", c.relowner))
                    ) a
                    WHERE n.nspname = 'public'
                      AND a.grantee = 0
                    """
                )
            )
        ).fetchall()
        assert obj_leaks == []

    async def test_default_acls_fence_public_and_definer_is_isolated(self, db_connection):
        # 1. Default ACLs for eduintel_job_definer must exist and exclude PUBLIC EXECUTE
        defacl_rows = (
            await db_connection.execute(
                text(
                    """
                    SELECT
                        r.rolname,
                        COALESCE(n.nspname, '(cluster-global)') AS schema_scope,
                        d.defaclacl IS NOT NULL AS has_entry,
                        NOT EXISTS (
                            SELECT 1 FROM aclexplode(d.defaclacl) a
                            WHERE a.grantee = 0 AND a.privilege_type = 'EXECUTE'
                        ) AS public_fenced
                    FROM pg_roles r
                    LEFT JOIN pg_default_acl d ON d.defaclrole = r.oid AND d.defaclobjtype = 'f'
                    LEFT JOIN pg_namespace n ON n.oid = d.defaclnamespace
                    WHERE r.rolname = 'eduintel_job_definer'
                    """
                )
            )
        ).fetchall()
        assert len(defacl_rows) >= 1
        assert all(r.has_entry and r.public_fenced for r in defacl_rows)

        # 2. Function ownership, SECURITY DEFINER, and fixed search_path
        proc_meta = (
            await db_connection.execute(
                text(
                    """
                    SELECT
                        p.proname,
                        pg_get_userbyid(p.proowner) AS owner_name,
                        p.prosecdef,
                        p.proconfig
                    FROM pg_proc p
                    JOIN pg_namespace n ON n.oid = p.pronamespace
                    WHERE n.nspname = 'public'
                      AND p.proname IN (
                          'fn_claim_outbox_batch',
                          'fn_acknowledge_outbox_batch',
                          'fn_resolve_and_claim_job',
                          'fn_reap_stale_jobs_batch',
                          'fn_reap_lost_queued_jobs_batch'
                      )
                    """
                )
            )
        ).fetchall()
        assert len(proc_meta) == 5
        for row in proc_meta:
            assert row.owner_name == "eduintel_job_definer"
            assert row.prosecdef is True
            assert row.proconfig == ["search_path=public, pg_temp"] or row.proconfig == ["search_path=public,pg_temp"]

        # 3. eduintel_job_definer schema privileges: USAGE only (no CREATE) and zero unrelated domain sequence/table access
        schema_priv = (
            await db_connection.execute(
                text(
                    """
                    SELECT
                        has_schema_privilege('eduintel_job_definer', 'public', 'USAGE') AS has_usage,
                        has_schema_privilege('eduintel_job_definer', 'public', 'CREATE') AS has_create
                    """
                )
            )
        ).fetchone()
        assert schema_priv.has_usage is True
        assert schema_priv.has_create is False

        domain_seq_leaks = (
            await db_connection.execute(
                text(
                    """
                    SELECT c.relname
                    FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public'
                      AND c.relkind = 'S'
                      AND c.oid != COALESCE(pg_get_serial_sequence('public.job_outbox', 'id')::regclass, 0::oid)
                      AND (
                          has_sequence_privilege('eduintel_job_definer', c.oid, 'USAGE')
                          OR has_sequence_privilege('eduintel_job_definer', c.oid, 'SELECT')
                          OR has_sequence_privilege('eduintel_job_definer', c.oid, 'UPDATE')
                      )
                    """
                )
            )
        ).fetchall()
        assert domain_seq_leaks == []

        domain_table_leaks = (
            await db_connection.execute(
                text(
                    """
                    SELECT c.relname
                    FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public'
                      AND c.relkind IN ('r', 'p')
                      AND c.relname NOT IN ('background_jobs', 'job_outbox', 'job_attempts')
                      AND has_table_privilege('eduintel_job_definer', c.oid, 'SELECT, INSERT, UPDATE, DELETE')
                    """
                )
            )
        ).fetchall()
        assert domain_table_leaks == []

    async def test_recursive_set_role_isolation_and_daemon_function_matrix(self, db_connection):
        # 1. PostgreSQL 16 transitive SET ROLE reachability check (accounting for set_option on all edges)
        escalation_paths = (
            await db_connection.execute(
                text(
                    """
                    WITH RECURSIVE set_role_graph AS (
                        SELECT
                            m.member AS member_oid,
                            r_sub.rolname AS member_role,
                            m.roleid AS parent_oid,
                            r_par.rolname AS parent_role,
                            1 AS depth,
                            ARRAY[r_sub.rolname, r_par.rolname] AS path
                        FROM pg_auth_members m
                        JOIN pg_roles r_sub ON r_sub.oid = m.member
                        JOIN pg_roles r_par ON r_par.oid = m.roleid
                        WHERE r_sub.rolname IN ('eduintel_app', 'eduintel_dispatcher', 'eduintel_worker', 'eduintel_reaper')
                          AND m.set_option = TRUE

                        UNION ALL

                        SELECT
                            srg.member_oid,
                            srg.member_role,
                            m.roleid AS parent_oid,
                            r_par.rolname AS parent_role,
                            srg.depth + 1,
                            srg.path || r_par.rolname
                        FROM set_role_graph srg
                        JOIN pg_auth_members m ON m.member = srg.parent_oid
                        JOIN pg_roles r_par ON r_par.oid = m.roleid
                        WHERE m.set_option = TRUE
                          AND NOT (r_par.rolname = ANY(srg.path))
                    )
                    SELECT member_role, parent_role
                    FROM set_role_graph srg
                    JOIN pg_roles r ON r.oid = srg.parent_oid
                    WHERE r.rolname IN ('eduintel_job_definer', 'eduintel_migrator')
                       OR r.rolsuper
                       OR r.rolbypassrls
                    """
                )
            )
        ).fetchall()
        assert escalation_paths == []

        # 2. Effective EXECUTE privilege matrix per daemon & app role
        expected_matrix = {
            ("fn_claim_outbox_batch", "eduintel_dispatcher"): True,
            ("fn_acknowledge_outbox_batch", "eduintel_dispatcher"): True,
            ("fn_resolve_and_claim_job", "eduintel_worker"): True,
            ("fn_reap_stale_jobs_batch", "eduintel_reaper"): True,
            ("fn_reap_lost_queued_jobs_batch", "eduintel_reaper"): True,
        }
        matrix_rows = (
            await db_connection.execute(
                text(
                    """
                    SELECT
                        p.proname AS fn_name,
                        r.rolname AS role_name,
                        has_function_privilege(r.rolname, p.oid, 'EXECUTE') AS allowed
                    FROM pg_proc p
                    JOIN pg_namespace n ON n.oid = p.pronamespace
                    CROSS JOIN (
                        SELECT 'eduintel_app' AS rolname
                        UNION ALL SELECT 'eduintel_dispatcher'
                        UNION ALL SELECT 'eduintel_worker'
                        UNION ALL SELECT 'eduintel_reaper'
                    ) r
                    WHERE n.nspname = 'public'
                      AND p.proname IN (
                          'fn_claim_outbox_batch',
                          'fn_acknowledge_outbox_batch',
                          'fn_resolve_and_claim_job',
                          'fn_reap_stale_jobs_batch',
                          'fn_reap_lost_queued_jobs_batch'
                      )
                    """
                )
            )
        ).fetchall()
        assert len(matrix_rows) == 20
        for row in matrix_rows:
            assert row.allowed is expected_matrix.get((row.fn_name, row.role_name), False)

        # 3. Dispatcher and reaper must hold ZERO direct table/sequence privileges
        direct_leaks = (
            await db_connection.execute(
                text(
                    """
                    SELECT r.rolname, c.relname
                    FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    CROSS JOIN (SELECT 'eduintel_dispatcher' AS rolname UNION ALL SELECT 'eduintel_reaper') r
                    WHERE n.nspname = 'public'
                      AND c.relkind IN ('r', 'p', 'S')
                      AND (
                          has_table_privilege(r.rolname, c.oid, 'SELECT')
                          OR has_table_privilege(r.rolname, c.oid, 'INSERT')
                          OR has_table_privilege(r.rolname, c.oid, 'UPDATE')
                          OR has_table_privilege(r.rolname, c.oid, 'DELETE')
                      )
                    """
                )
            )
        ).fetchall()
        assert direct_leaks == []


class TestPhase62ConcurrencyFailureScenarios:
    async def test_scenario_a_expired_dispatching_reclaimed_with_new_generation(self):
        async with _provision_isolated_institution() as (inst_id, mig_factory):
            async with (
                _role_session_factory("eduintel_dispatcher", "DISPATCHER_DATABASE_URL") as disp_factory,
                _role_session_factory("eduintel_app", "TEST_DATABASE_URL") as app_factory,
            ):
                async with app_factory() as s:
                    async with s.begin():
                        await s.execute(text("SELECT set_config('app.current_institution_id', :i, true)"), {"i": str(inst_id)})
                        job = await enqueue_job(s, institution_id=inst_id, job_type="system.noop", payload={"echo": "a"})
                        job_id = job.id

                disp1 = OutboxDispatcher(session_factory=disp_factory, redis_pool=MagicMock(), lease_seconds=0)
                claimed1 = await disp1.claim_batch(uuid.uuid4())
                target1 = [c for c in claimed1 if c.job_id == job_id]
                assert len(target1) == 1
                assert target1[0].dispatch_generation == 1

                # Simulate crash before Redis publication; lease (0s) already expired
                await asyncio.sleep(0.05)

                disp2 = OutboxDispatcher(session_factory=disp_factory, redis_pool=MagicMock(), lease_seconds=30)
                claimed2 = await disp2.claim_batch(uuid.uuid4())
                target2 = [c for c in claimed2 if c.job_id == job_id]
                assert len(target2) == 1
                assert target2[0].dispatch_generation == 2
                assert target2[0].dispatch_token != target1[0].dispatch_token

                async with mig_factory() as s:
                    row = (await s.execute(text("SELECT status, dispatch_generation FROM background_jobs WHERE id = :id"), {"id": job_id})).fetchone()
                    assert row.status == JobStatus.DISPATCHING.value
                    assert row.dispatch_generation == 2

    async def test_scenarios_b_and_c_early_worker_claim_and_late_ack_noop(self):
        async with _provision_isolated_institution() as (inst_id, mig_factory):
            async with (
                _role_session_factory("eduintel_dispatcher", "DISPATCHER_DATABASE_URL") as disp_factory,
                _role_session_factory("eduintel_worker", "WORKER_DATABASE_URL") as worker_factory,
                _role_session_factory("eduintel_app", "TEST_DATABASE_URL") as app_factory,
            ):
                async with app_factory() as s:
                    async with s.begin():
                        await s.execute(text("SELECT set_config('app.current_institution_id', :i, true)"), {"i": str(inst_id)})
                        job = await enqueue_job(s, institution_id=inst_id, job_type="system.noop", payload={"echo": "early"})
                        job_id = job.id

                disp = OutboxDispatcher(session_factory=disp_factory, redis_pool=MagicMock(), lease_seconds=30)
                claim_tok = uuid.uuid4()
                claimed = [c for c in await disp.claim_batch(claim_tok) if c.job_id == job_id]
                assert len(claimed) == 1

                # Worker consumes BEFORE dispatcher acknowledges (Early Arrival Protocol)
                outcome = await process_job_delivery(
                    session_factory=worker_factory,
                    job_id=job_id,
                    dispatch_token=claimed[0].dispatch_token,
                    worker_id="worker-early-1",
                )
                assert outcome == "completed"

                # Delayed dispatcher ack must match 0 rows and leave COMPLETED state pristine
                acked = await disp.acknowledge_batch(claim_tok, claimed)
                assert acked == 0

                async with mig_factory() as s:
                    row = (await s.execute(text("SELECT status FROM background_jobs WHERE id = :id"), {"id": job_id})).fetchone()
                    assert row.status == JobStatus.COMPLETED.value

    async def test_scenarios_d_and_e_stale_ack_blocked_after_reaper_or_reclaim(self):
        async with _provision_isolated_institution() as (inst_id, mig_factory):
            async with (
                _role_session_factory("eduintel_dispatcher", "DISPATCHER_DATABASE_URL") as disp_factory,
                _role_session_factory("eduintel_worker", "WORKER_DATABASE_URL") as worker_factory,
                _role_session_factory("eduintel_reaper", "REAPER_DATABASE_URL") as reaper_factory,
                _role_session_factory("eduintel_app", "TEST_DATABASE_URL") as app_factory,
            ):
                async def _hang_forever(ctx):
                    await asyncio.sleep(5)
                    return {}

                job_registry.register("test.reap_d", _hang_forever, max_attempts=3, timeout_seconds=1, backoff_base_seconds=1)

                async with app_factory() as s:
                    async with s.begin():
                        await s.execute(text("SELECT set_config('app.current_institution_id', :i, true)"), {"i": str(inst_id)})
                        job = await enqueue_job(s, institution_id=inst_id, job_type="test.reap_d", payload={})
                        job_id = job.id

                disp = OutboxDispatcher(session_factory=disp_factory, redis_pool=MagicMock(), lease_seconds=30)
                claim_tok = uuid.uuid4()
                claimed = [c for c in await disp.claim_batch(claim_tok) if c.job_id == job_id]
                assert len(claimed) == 1

                # Worker resolves & claims directly, then simulates crash by leaving lock expired in DB
                async with worker_factory() as s:
                    async with s.begin():
                        await s.execute(
                            text("SELECT * FROM public.fn_resolve_and_claim_job(:j, :t, 'worker-crash', interval '0 seconds')"),
                            {"j": job_id, "t": claimed[0].dispatch_token},
                        )

                await asyncio.sleep(0.05)
                reaper = JobReaper(session_factory=reaper_factory)
                assert await reaper.reap_stale_jobs() >= 1

                # Stale dispatcher attempts late ack with old claim_token & dispatch_token
                acked = await disp.acknowledge_batch(claim_tok, claimed)
                assert acked == 0

                async with mig_factory() as s:
                    j_row = (await s.execute(text("SELECT status FROM background_jobs WHERE id = :id"), {"id": job_id})).fetchone()
                    o_row = (await s.execute(text("SELECT status FROM job_outbox WHERE job_id = :id"), {"id": job_id})).fetchone()
                    assert j_row.status == JobStatus.RETRYING.value
                    assert o_row is not None and o_row.status == "READY"

    async def test_scenario_f_cancellation_races_with_recovery(self):
        async with _provision_isolated_institution() as (inst_id, mig_factory):
            async with (
                _role_session_factory("eduintel_dispatcher", "DISPATCHER_DATABASE_URL") as disp_factory,
                _role_session_factory("eduintel_app", "TEST_DATABASE_URL") as app_factory,
            ):
                async with app_factory() as s:
                    async with s.begin():
                        await s.execute(text("SELECT set_config('app.current_institution_id', :i, true)"), {"i": str(inst_id)})
                        job = await enqueue_job(s, institution_id=inst_id, job_type="system.noop", payload={})
                        job_id = job.id

                disp1 = OutboxDispatcher(session_factory=disp_factory, redis_pool=MagicMock(), lease_seconds=0)
                claimed1 = [c for c in await disp1.claim_batch(uuid.uuid4()) if c.job_id == job_id]
                assert len(claimed1) == 1

                # Cancel executes following background_jobs -> job_outbox hierarchy
                async with app_factory() as s:
                    async with s.begin():
                        await s.execute(text("SELECT set_config('app.current_institution_id', :i, true)"), {"i": str(inst_id)})
                        cancelled, already = await cancel_job(s, institution_id=inst_id, job_id=job_id)
                        assert cancelled.status == JobStatus.CANCELLED.value
                        assert already is False

                # Subsequent dispatcher claim must ignore the cancelled job
                disp2 = OutboxDispatcher(session_factory=disp_factory, redis_pool=MagicMock(), lease_seconds=30)
                assert [c for c in await disp2.claim_batch(uuid.uuid4()) if c.job_id == job_id] == []

    async def test_scenarios_g_and_h_concurrent_reapers_and_lost_queued_recovery(self):
        async with _provision_isolated_institution() as (inst_id, mig_factory):
            async with (
                _role_session_factory("eduintel_dispatcher", "DISPATCHER_DATABASE_URL") as disp_factory,
                _role_session_factory("eduintel_worker", "WORKER_DATABASE_URL") as worker_factory,
                _role_session_factory("eduintel_reaper", "REAPER_DATABASE_URL") as reaper_factory,
                _role_session_factory("eduintel_app", "TEST_DATABASE_URL") as app_factory,
            ):
                async with app_factory() as s:
                    async with s.begin():
                        await s.execute(text("SELECT set_config('app.current_institution_id', :i, true)"), {"i": str(inst_id)})
                        job_g = await enqueue_job(s, institution_id=inst_id, job_type="system.noop", payload={"case": "g"})
                        job_h = await enqueue_job(s, institution_id=inst_id, job_type="system.noop", payload={"case": "h"})
                        id_g, id_h = job_g.id, job_h.id

                disp = OutboxDispatcher(session_factory=disp_factory, redis_pool=MagicMock(), lease_seconds=30)
                tok = uuid.uuid4()
                claimed = await disp.claim_batch(tok)
                cg = [c for c in claimed if c.job_id == id_g][0]
                ch = [c for c in claimed if c.job_id == id_h][0]

                # Scenario G: claim G as worker with 0s lease, then run 2 reapers concurrently
                async with worker_factory() as s:
                    async with s.begin():
                        await s.execute(
                            text("SELECT * FROM public.fn_resolve_and_claim_job(:j, :t, 'worker-g', interval '0 seconds')"),
                            {"j": id_g, "t": cg.dispatch_token},
                        )
                # Scenario H: ack H as QUEUED and backdate queued_at
                assert await disp.acknowledge_batch(tok, [ch]) == 1
                async with mig_factory() as s:
                    async with s.begin():
                        await s.execute(
                            text("UPDATE public.background_jobs SET queued_at = clock_timestamp() - interval '10 minutes' WHERE id = :id"),
                            {"id": id_h},
                        )

                await asyncio.sleep(0.05)
                reaper1 = JobReaper(session_factory=reaper_factory, lost_threshold_seconds=60)
                reaper2 = JobReaper(session_factory=reaper_factory, lost_threshold_seconds=60)
                r1, r2 = await asyncio.gather(reaper1.run_once(), reaper2.run_once())
                assert (r1.stale_reaped_count + r2.stale_reaped_count) >= 1
                assert (r1.lost_queued_recovered_count + r2.lost_queued_recovered_count) >= 1

                async with mig_factory() as s:
                    row_h = (await s.execute(text("SELECT status FROM background_jobs WHERE id = :id"), {"id": id_h})).fetchone()
                    assert row_h.status == JobStatus.RETRYING.value

    async def test_cross_tenant_rls_isolation_on_job_tables(self):
        async with _provision_isolated_institution() as (inst_a, _), _provision_isolated_institution() as (inst_b, _):
            async with _role_session_factory("eduintel_app", "TEST_DATABASE_URL") as app_factory:
                async with app_factory() as s:
                    async with s.begin():
                        await s.execute(text("SELECT set_config('app.current_institution_id', :i, true)"), {"i": str(inst_a)})
                        job_a = await enqueue_job(s, institution_id=inst_a, job_type="system.noop", payload={"tenant": "A"})
                        job_a_id = job_a.id

                # Tenant B cannot select Tenant A's job or outbox row under FORCE RLS
                async with app_factory() as s:
                    async with s.begin():
                        await s.execute(text("SELECT set_config('app.current_institution_id', :i, true)"), {"i": str(inst_b)})
                        res = (await s.execute(text("SELECT id FROM public.background_jobs WHERE id = :j"), {"j": job_a_id})).fetchall()
                        outbox_res = (await s.execute(text("SELECT id FROM public.job_outbox WHERE job_id = :j"), {"j": job_a_id})).fetchall()
                        assert res == []
                        assert outbox_res == []
