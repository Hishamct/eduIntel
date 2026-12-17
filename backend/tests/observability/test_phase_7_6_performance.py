"""Phase 7.6 tests covering composite indexes, SQL query consolidation, pool hardening & EXPLAIN plans."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import build_engine_connect_args, engine
from app.jobs.db import create_daemon_engine
from app.jobs.models import BackgroundJob, JobStatus
from app.observability.models import LLMUsageLog
from app.observability.service import get_job_observability_summary, get_llm_usage_summary

EXPECTED_PHASE_7_6_INDEXES = {
    "llm_usage_logs": {
        "ix_llm_usage_logs_inst_created",
        "ix_llm_usage_logs_inst_provider_created",
    },
    "audit_logs": {"ix_audit_logs_inst_created"},
    "agent_trace_logs": {
        "ix_agent_trace_logs_inst_created",
        "ix_agent_trace_logs_inst_trace_step",
    },
    "background_jobs": {"ix_background_jobs_inst_created"},
    "job_attempts": {"ix_job_attempts_inst_started"},
    "study_materials": {"ix_study_materials_inst_created"},
    "homework_submissions": {"ix_homework_sub_inst_created"},
}


def _collect_indexes_and_nodes(plan_node: dict, node_types: set[str], indexes: set[str]) -> None:
    if "Node Type" in plan_node:
        node_types.add(str(plan_node["Node Type"]))
    if "Index Name" in plan_node:
        indexes.add(str(plan_node["Index Name"]))
    for sub in plan_node.get("Plans", []):
        _collect_indexes_and_nodes(sub, node_types, indexes)


@pytest.mark.asyncio
async def test_phase_7_6_composite_indexes_exist_in_pg16(db_connection) -> None:
    rows = (
        await db_connection.execute(
            text(
                """
                SELECT tablename, indexname
                FROM pg_indexes
                WHERE schemaname = 'public'
                  AND tablename = ANY(:tables)
                """
            ),
            {"tables": list(EXPECTED_PHASE_7_6_INDEXES.keys())},
        )
    ).all()

    by_table: dict[str, set[str]] = {}
    for table_name, index_name in rows:
        by_table.setdefault(str(table_name), set()).add(str(index_name))

    for table_name, required_indexes in EXPECTED_PHASE_7_6_INDEXES.items():
        present = by_table.get(table_name, set())
        missing = required_indexes - present
        assert not missing, f"Table {table_name} missing Phase 7.6 composite indexes: {missing}"


@pytest.mark.asyncio
async def test_phase_7_6_analytics_query_consolidation_and_parity(db_connection, test_engine) -> None:
    inst_id = uuid.UUID(settings.DEFAULT_PILOT_INSTITUTION_UUID)
    await db_connection.execute(
        text("SELECT set_config('app.current_institution_id', :inst_id, false)"),
        {"inst_id": str(inst_id)},
    )
    now = datetime.now(UTC)
    pacific_today_start = (
        now.astimezone(ZoneInfo("America/Los_Angeles"))
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .astimezone(UTC)
    )
    earlier_today_outside_minute = max(pacific_today_start, now - timedelta(minutes=5))

    async with AsyncSession(bind=db_connection, expire_on_commit=False) as db_session:
        # Seed mixed Gemini + Groq usage inside both minute and day windows
        db_session.add_all(
            [
                LLMUsageLog(
                    institution_id=inst_id,
                    endpoint="portal-assistant/generate",
                    provider="gemini",
                    model="gemini-1.5-flash",
                    input_tokens=100,
                    output_tokens=50,
                    latency_ms=110,
                    used_fallback=False,
                    estimated_cost_inr=0.05,
                    created_at=now - timedelta(seconds=20),
                ),
                LLMUsageLog(
                    institution_id=inst_id,
                    endpoint="portal-assistant/generate",
                    provider="gemini",
                    model="gemini-1.5-flash",
                    input_tokens=200,
                    output_tokens=100,
                    latency_ms=130,
                    used_fallback=False,
                    estimated_cost_inr=0.10,
                    created_at=earlier_today_outside_minute,
                ),
                LLMUsageLog(
                    institution_id=inst_id,
                    endpoint="admin-assistant/generate",
                    provider="groq",
                    model="openai/gpt-oss-120b",
                    input_tokens=400,
                    output_tokens=200,
                    latency_ms=90,
                    used_fallback=True,
                    estimated_cost_inr=0.0,
                    created_at=now - timedelta(seconds=15),
                ),
            ]
        )

        # Seed background jobs (completed + failed + still queued without started_at)
        db_session.add_all(
            [
                BackgroundJob(
                    institution_id=inst_id,
                    job_type="rag.ingest",
                    idempotency_key=f"perf-job-1-{uuid.uuid4().hex[:6]}",
                    status=JobStatus.COMPLETED.value,
                    payload={"doc_id": "1"},
                    attempt_count=1,
                    max_attempts=3,
                    created_at=now - timedelta(minutes=10),
                    queued_at=now - timedelta(minutes=10) + timedelta(milliseconds=40),
                    started_at=now - timedelta(minutes=10) + timedelta(milliseconds=140),
                    completed_at=now - timedelta(minutes=10) + timedelta(milliseconds=400),
                    updated_at=now,
                ),
                BackgroundJob(
                    institution_id=inst_id,
                    job_type="email.send",
                    idempotency_key=f"perf-job-2-{uuid.uuid4().hex[:6]}",
                    status=JobStatus.QUEUED.value,
                    payload={"to": "parent@example.com"},
                    attempt_count=0,
                    max_attempts=3,
                    created_at=now - timedelta(minutes=2),
                    queued_at=now - timedelta(minutes=2) + timedelta(milliseconds=25),
                    started_at=None,
                    updated_at=now,
                ),
            ]
        )
        await db_session.flush()

        executed_sql: list[str] = []

        def _count_sql(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
            executed_sql.append(statement)

        sync_engine = test_engine.sync_engine
        event.listen(sync_engine, "before_cursor_execute", _count_sql)
        try:
            executed_sql.clear()
            llm_summary = await get_llm_usage_summary(db_session, inst_id, since_days=30)
            llm_query_count = len(executed_sql)

            executed_sql.clear()
            job_summary = await get_job_observability_summary(db_session, institution_id=inst_id, since_hours=24)
            job_query_count = len(executed_sql)
        finally:
            event.remove(sync_engine, "before_cursor_execute", _count_sql)

    # Consolidated from 8 -> 4 SQL statements for LLM summary and 8 -> 6 for job summary
    assert llm_query_count == 4, f"Expected consolidated 4 queries for get_llm_usage_summary, got {llm_query_count}"
    assert job_query_count == 6, f"Expected consolidated 6 queries for get_job_observability_summary, got {job_query_count}"

    assert llm_summary["gemini_quota"]["requests_used_today"] >= 2
    assert llm_summary["gemini_quota"]["requests_used_this_minute"] >= 1
    assert llm_summary["groq_quota"]["requests_used_today"] >= 1
    assert llm_summary["groq_quota"]["requests_used_this_minute"] >= 1
    assert llm_summary["groq_quota"]["tokens_used_today"] >= 600
    assert llm_summary["groq_quota"]["tokens_used_this_minute"] >= 600

    assert job_summary["total_jobs_in_window"] >= 2
    assert job_summary["queue_wait_ms"]["avg_ms"] is not None
    assert job_summary["dispatch_lag_ms"]["avg_ms"] is not None


@pytest.mark.asyncio
async def test_phase_7_6_explain_analyze_uses_composite_indexes(db_connection) -> None:
    inst_id = uuid.UUID(settings.DEFAULT_PILOT_INSTITUTION_UUID)
    await db_connection.execute(
        text("SELECT set_config('app.current_institution_id', :inst_id, false)"),
        {"inst_id": str(inst_id)},
    )
    cutoff = datetime.now(UTC) - timedelta(days=1)

    # On tiny test tables PG may weigh seqscan cheaply; force index preference strictly
    # inside this local savepoint to verify planner bind compatibility against our DDL index names.
    await db_connection.execute(text("SET LOCAL enable_seqscan = off"))
    try:
        plan_raw = (
            await db_connection.execute(
                text(
                    """
                    EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)
                    SELECT COUNT(id)
                    FROM llm_usage_logs
                    WHERE institution_id = :inst_id
                      AND provider = 'gemini'
                      AND created_at >= :cutoff
                    """
                ),
                {"inst_id": inst_id, "cutoff": cutoff},
            )
        ).scalar_one()
    finally:
        await db_connection.execute(text("SET LOCAL enable_seqscan = on"))

    plan_doc = plan_raw[0] if isinstance(plan_raw, list) else json.loads(plan_raw)[0]
    node_types: set[str] = set()
    indexes: set[str] = set()
    _collect_indexes_and_nodes(plan_doc["Plan"], node_types, indexes)
    assert any("Index" in n for n in node_types), f"Expected index scan node, got {node_types}"
    assert any(idx.startswith("ix_llm_usage_logs_") for idx in indexes), (
        f"Expected llm_usage_logs index scan, used {indexes}"
    )


@pytest.mark.asyncio
async def test_phase_7_6_pool_and_statement_timeout_hardening() -> None:
    assert settings.DB_POOL_SIZE == 10
    assert settings.DB_MAX_OVERFLOW == 5
    assert settings.DB_POOL_USE_LIFO is True
    assert settings.DB_STATEMENT_TIMEOUT_MS == 30000
    assert settings.JOB_DAEMON_DB_POOL_SIZE == 5
    assert settings.JOB_DAEMON_DB_MAX_OVERFLOW == 5

    assert build_engine_connect_args(30000) == {"server_settings": {"statement_timeout": "30000"}}
    assert build_engine_connect_args(0) == {}

    async with engine.connect() as conn:
        db_timeout = (await conn.execute(text("SHOW statement_timeout"))).scalar_one()
        assert db_timeout == "30s"

    daemon_engine = create_daemon_engine(settings.DATABASE_URL)
    try:
        assert daemon_engine.pool.size() == settings.JOB_DAEMON_DB_POOL_SIZE
    finally:
        await daemon_engine.dispose()
