"""phase 7.6 evidence-driven composite performance indexes

Revision ID: f6a7b8c9d0e1
Revises: e5f6a7b8c9d0
Create Date: 2026-12-13 08:10:00.000000

Phase 7 Step 7.6:
Adds multi-tenant composite B-Tree indexes aligned with hot windowed analytics
and chronological listing queries across observability, background jobs, and
academic domain tables (`llm_usage_logs`, `audit_logs`, `agent_trace_logs`,
`background_jobs`, `job_attempts`, `study_materials`, `homework_submissions`).
"""

from collections.abc import Sequence

from alembic import op

revision: str = "f6a7b8c9d0e1"
down_revision: str | None = "e5f6a7b8c9d0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX_SPECS: tuple[tuple[str, str, list[str]], ...] = (
    ("ix_llm_usage_logs_inst_created", "llm_usage_logs", ["institution_id", "created_at"]),
    (
        "ix_llm_usage_logs_inst_provider_created",
        "llm_usage_logs",
        ["institution_id", "provider", "created_at"],
    ),
    ("ix_audit_logs_inst_created", "audit_logs", ["institution_id", "created_at"]),
    ("ix_agent_trace_logs_inst_created", "agent_trace_logs", ["institution_id", "created_at"]),
    (
        "ix_agent_trace_logs_inst_trace_step",
        "agent_trace_logs",
        ["institution_id", "trace_id", "step_order"],
    ),
    ("ix_background_jobs_inst_created", "background_jobs", ["institution_id", "created_at"]),
    ("ix_job_attempts_inst_started", "job_attempts", ["institution_id", "started_at"]),
    ("ix_study_materials_inst_created", "study_materials", ["institution_id", "created_at"]),
    ("ix_homework_sub_inst_created", "homework_submissions", ["institution_id", "created_at"]),
)


def upgrade() -> None:
    for index_name, table_name, columns in _INDEX_SPECS:
        op.create_index(index_name, table_name, columns, unique=False)


def downgrade() -> None:
    for index_name, table_name, _ in reversed(_INDEX_SPECS):
        op.drop_index(index_name, table_name=table_name)
