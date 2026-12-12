"""Phase 7.6 reproducible PostgreSQL 16 EXPLAIN (ANALYZE, BUFFERS) benchmark script.

Runs inside a single rolled-back transaction against the configured test database
so zero synthetic rows persist while collecting real planner execution metrics.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import asyncpg

from app.core.config import settings

BENCHMARK_QUERIES: tuple[tuple[str, str], ...] = (
    (
        "llm_usage_provider_window",
        """
        SELECT
            COALESCE(SUM(CASE WHEN created_at >= $3 THEN 1 ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN created_at >= $4 THEN 1 ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN created_at >= $3 THEN COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0) ELSE 0 END), 0)
        FROM llm_usage_logs
        WHERE institution_id = $1 AND provider = $2 AND created_at >= $3
        """,
    ),
    (
        "llm_usage_summary_window",
        """
        SELECT endpoint, COUNT(id), AVG(latency_ms), SUM(estimated_cost_inr)
        FROM llm_usage_logs
        WHERE institution_id = $1 AND created_at >= $3
        GROUP BY endpoint
        """,
    ),
    (
        "audit_logs_window",
        """
        SELECT COUNT(id), COALESCE(SUM(CASE WHEN was_blocked THEN 1 ELSE 0 END), 0)
        FROM audit_logs
        WHERE institution_id = $1 AND created_at >= $3
        """,
    ),
    (
        "agent_trace_detail_lookup",
        """
        SELECT node_name, step_order, duration_ms, status
        FROM agent_trace_logs
        WHERE institution_id = $1 AND trace_id = $5
        ORDER BY step_order
        """,
    ),
    (
        "background_jobs_window_stats",
        """
        SELECT
            COUNT(id),
            AVG(CASE WHEN started_at IS NOT NULL THEN GREATEST(0.0, EXTRACT(EPOCH FROM (started_at - COALESCE(queued_at, created_at))) * 1000.0) END),
            PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY CASE WHEN started_at IS NOT NULL THEN GREATEST(0.0, EXTRACT(EPOCH FROM (started_at - COALESCE(queued_at, created_at))) * 1000.0) END)
        FROM background_jobs
        WHERE institution_id = $1 AND created_at >= $3
        """,
    ),
    (
        "homework_submissions_recent",
        """
        SELECT id, student_id, status, created_at
        FROM homework_submissions
        WHERE institution_id = $1
        ORDER BY created_at DESC
        LIMIT 100
        """,
    ),
    (
        "study_materials_recent",
        """
        SELECT id, title, subject, created_at
        FROM study_materials
        WHERE institution_id = $1
        ORDER BY created_at DESC
        LIMIT 50
        """,
    ),
)


def _collect_plan_nodes(node: dict[str, Any], node_types: list[str], indexes_used: list[str]) -> None:
    node_type = node.get("Node Type")
    if node_type:
        node_types.append(str(node_type))
    index_name = node.get("Index Name")
    if index_name:
        indexes_used.append(str(index_name))
    for child in node.get("Plans", []):
        _collect_plan_nodes(child, node_types, indexes_used)


async def run_explain_benchmark(database_url: str | None = None) -> dict[str, Any]:
    effective_url = (
        database_url
        or os.getenv("MIGRATION_DATABASE_URL")
        or os.getenv("TEST_DATABASE_URL")
        or settings.DATABASE_URL
    )
    raw_url = effective_url.replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(raw_url)
    results: list[dict[str, Any]] = []
    tx = conn.transaction()
    await tx.start()
    try:
        # Disable RLS locally inside this rolled-back diagnostic tx ONLY as table owner
        # so multi-tenant distribution statistics reflect real cross-school table cardinality.
        target_inst = uuid.uuid4()
        noise_inst = uuid.uuid4()
        user_id = uuid.uuid4()
        trace_id = uuid.uuid4()
        now = datetime.now(UTC)

        await conn.execute("SELECT set_config('app.is_platform_admin', 'true', true)")
        await conn.execute("SELECT set_config('app.current_institution_id', $1, true)", str(target_inst))

        await conn.execute(
            "INSERT INTO institutions (id, name, slug, is_active, created_at) VALUES ($1, $2, $3, true, $4), ($5, $6, $7, true, $4)",
            target_inst,
            "Perf Target School",
            f"perf-target-{target_inst.hex[:8]}",
            now,
            noise_inst,
            "Perf Noise School",
            f"perf-noise-{noise_inst.hex[:8]}",
        )
        await conn.execute(
            "INSERT INTO users (id, email, name, hashed_password, role, is_active, is_platform_admin, created_at) VALUES ($1, $2, $3, $4, 'teacher', true, false, $5)",
            user_id,
            f"perf_{user_id.hex[:8]}@eduintel.test",
            "Perf Benchmark User",
            "unused-hash",
            now,
        )

        # Seed realistic multi-tenant volume (900 noise rows across 60 days, 100 target rows)
        llm_rows = []
        audit_rows = []
        trace_rows = []
        job_rows = []
        hw_rows = []
        mat_rows = []
        for idx in range(1000):
            inst = target_inst if idx < 80 else noise_inst
            ts = now - timedelta(minutes=idx * 60)
            provider = "groq" if idx % 3 == 0 else "gemini"
            t_id = trace_id if idx < 5 else uuid.uuid4()
            llm_rows.append((uuid.uuid4(), inst, "portal-assistant/generate", provider, "gemini-1.5-flash", 300, 150, 120, False, 0.01, ts))
            audit_rows.append((uuid.uuid4(), inst, user_id, "portal-assistant/chat", "sample query", False, None, False, 0, None, False, None, ts))
            trace_rows.append((uuid.uuid4(), inst, t_id, "portal_assistant", f"sess-{idx % 20}", "generate", (idx % 5) + 1, 45, "ok", None, ts))
            job_rows.append((uuid.uuid4(), inst, "rag.ingest", f"perf-{idx}", "COMPLETED", "{}", 1, 3, ts, ts + timedelta(milliseconds=40), ts + timedelta(milliseconds=120), ts + timedelta(milliseconds=350), ts))
            if idx < 300:
                hw_rows.append((uuid.uuid4(), inst, user_id, "Math", f"HW {idx}", "Desc", "uploads/hw.pdf", f"hw_{idx}.pdf", "submitted", ts, ts))
                mat_rows.append((uuid.uuid4(), inst, user_id, "Science", f"Mat {idx}", "Desc", "uploads/mat.pdf", f"mat_{idx}.pdf", "COMPLETED", ts, ts))

        await conn.executemany(
            "INSERT INTO llm_usage_logs (id, institution_id, endpoint, provider, model, input_tokens, output_tokens, latency_ms, used_fallback, estimated_cost_inr, created_at) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)",
            llm_rows,
        )
        await conn.executemany(
            "INSERT INTO audit_logs (id, institution_id, user_id, endpoint, query_text, was_blocked, block_reason, was_redacted, redaction_count, redacted_types, was_socratic_redirected, socratic_trigger_pattern, created_at) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13)",
            audit_rows,
        )
        await conn.executemany(
            "INSERT INTO agent_trace_logs (id, institution_id, trace_id, agent_name, session_id, node_name, step_order, duration_ms, status, error_message, created_at) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)",
            trace_rows,
        )
        await conn.executemany(
            "INSERT INTO background_jobs (id, institution_id, job_type, idempotency_key, status, payload, attempt_count, max_attempts, created_at, queued_at, started_at, completed_at, updated_at) VALUES ($1,$2,$3,$4,$5,$6::jsonb,$7,$8,$9,$10,$11,$12,$13)",
            job_rows,
        )
        await conn.executemany(
            "INSERT INTO homework_submissions (id, institution_id, student_id, subject, title, description, file_path, original_filename, status, created_at, updated_at) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)",
            hw_rows,
        )
        await conn.executemany(
            "INSERT INTO study_materials (id, institution_id, teacher_id, subject, title, description, file_path, original_filename, ingestion_status, created_at, updated_at) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)",
            mat_rows,
        )

        for tbl in ("llm_usage_logs", "audit_logs", "agent_trace_logs", "background_jobs", "homework_submissions", "study_materials"):
            await conn.execute(f"ANALYZE {tbl}")

        cutoff_day = now - timedelta(hours=24)
        cutoff_min = now - timedelta(minutes=1)
        params_map = {
            "llm_usage_provider_window": (target_inst, "groq", cutoff_day, cutoff_min),
            "llm_usage_summary_window": (target_inst, cutoff_day),
            "audit_logs_window": (target_inst, cutoff_day),
            "agent_trace_detail_lookup": (target_inst, trace_id),
            "background_jobs_window_stats": (target_inst, cutoff_day),
            "homework_submissions_recent": (target_inst,),
            "study_materials_recent": (target_inst,),
        }

        sql_overrides = {
            "llm_usage_summary_window": "SELECT endpoint, COUNT(id), AVG(latency_ms), SUM(estimated_cost_inr) FROM llm_usage_logs WHERE institution_id = $1 AND created_at >= $2 GROUP BY endpoint",
            "audit_logs_window": "SELECT COUNT(id), COALESCE(SUM(CASE WHEN was_blocked THEN 1 ELSE 0 END), 0) FROM audit_logs WHERE institution_id = $1 AND created_at >= $2",
            "agent_trace_detail_lookup": "SELECT node_name, step_order, duration_ms, status FROM agent_trace_logs WHERE institution_id = $1 AND trace_id = $2 ORDER BY step_order",
            "background_jobs_window_stats": "SELECT COUNT(id), AVG(CASE WHEN started_at IS NOT NULL THEN GREATEST(0.0, EXTRACT(EPOCH FROM (started_at - COALESCE(queued_at, created_at))) * 1000.0) END), PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY CASE WHEN started_at IS NOT NULL THEN GREATEST(0.0, EXTRACT(EPOCH FROM (started_at - COALESCE(queued_at, created_at))) * 1000.0) END) FROM background_jobs WHERE institution_id = $1 AND created_at >= $2",
        }

        for name, default_sql in BENCHMARK_QUERIES:
            sql = sql_overrides.get(name, default_sql).strip()
            explain_sql = f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {sql}"
            raw_plan = await conn.fetchval(explain_sql, *params_map[name])
            plan_json = json.loads(raw_plan)[0]
            node_types: list[str] = []
            indexes_used: list[str] = []
            _collect_plan_nodes(plan_json["Plan"], node_types, indexes_used)
            results.append(
                {
                    "query": name,
                    "execution_time_ms": round(float(plan_json.get("Execution Time", 0.0)), 3),
                    "planning_time_ms": round(float(plan_json.get("Planning Time", 0.0)), 3),
                    "node_types": sorted(set(node_types)),
                    "indexes_used": sorted(set(indexes_used)),
                    "shared_hit_blocks": int(plan_json["Plan"].get("Shared Hit Blocks", 0)),
                    "shared_read_blocks": int(plan_json["Plan"].get("Shared Read Blocks", 0)),
                }
            )
    finally:
        await tx.rollback()
        await conn.close()

    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "seeded_rows_per_core_table": 1000,
        "benchmarks": results,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run PostgreSQL 16 EXPLAIN (ANALYZE, BUFFERS) benchmark.")
    parser.add_argument("--database-url", default=None, help="Explicit asyncpg/SQLAlchemy database URL.")
    parser.add_argument(
        "--json-output",
        default=str(Path(__file__).resolve().parents[1] / "app" / "observability" / "perf_benchmark_results.json"),
        help="Path to write JSON benchmark report.",
    )
    args = parser.parse_args()
    output = asyncio.run(run_explain_benchmark(args.database_url))
    out_path = Path(args.json_output)
    out_path.write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(output, indent=2))
