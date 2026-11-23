"""phase 6.3 async rag ingestion schema and worker role grants

Revision ID: e5f6a7b8c9d0
Revises: d4e5f6a7b8c9
Create Date: 2026-12-07 12:42:00.000000

Phase 6 Step 6.3:
- Extends `study_materials` with `ingestion_status`, `ingestion_job_id`,
  `ingestion_error`, and `ingested_at` for durable asynchronous RAG indexing.
- Backfills pre-existing `study_materials` rows deterministically.
- Grants `eduintel_worker` minimal RLS-scoped DML privileges on domain,
  observability, and FinOps tables required by async RAG ingestion and
  parent progress report jobs.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e5f6a7b8c9d0"
down_revision: str | None = "d4e5f6a7b8c9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # -------------------------------------------------------------------------
    # 1. Extend study_materials with async RAG ingestion tracking columns
    # -------------------------------------------------------------------------
    op.add_column(
        "study_materials",
        sa.Column(
            "ingestion_status",
            sa.String(length=30),
            nullable=False,
            server_default=sa.text("'PENDING'"),
        ),
    )
    op.add_column(
        "study_materials",
        sa.Column(
            "ingestion_job_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("background_jobs.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "study_materials",
        sa.Column("ingestion_error", sa.Text(), nullable=True),
    )
    op.add_column(
        "study_materials",
        sa.Column("ingested_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_check_constraint(
        "ck_study_materials_ingestion_status",
        "study_materials",
        "ingestion_status IN ('PENDING', 'QUEUED', 'PROCESSING', 'COMPLETED', 'FAILED', 'SKIPPED')",
    )
    op.create_index(
        "ix_study_materials_ingestion_job_id",
        "study_materials",
        ["ingestion_job_id"],
    )

    # Backfill existing rows cleanly
    op.execute(
        sa.text(
            """
            UPDATE public.study_materials
            SET ingestion_status = CASE
                    WHEN extracted_text IS NOT NULL AND length(btrim(extracted_text)) > 0 THEN 'COMPLETED'
                    ELSE 'SKIPPED'
                END,
                ingested_at = CASE
                    WHEN extracted_text IS NOT NULL AND length(btrim(extracted_text)) > 0 THEN updated_at
                    ELSE NULL
                END;
            """
        )
    )

    # -------------------------------------------------------------------------
    # 2. Surgical RLS-Scoped Grants for `eduintel_worker`
    #    (eduintel_dispatcher and eduintel_reaper remain with ZERO table grants)
    # -------------------------------------------------------------------------
    op.execute(
        sa.text(
            """
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'eduintel_worker') THEN
                    -- Study material metadata & ingestion status transitions (RLS enforced)
                    GRANT SELECT, UPDATE ON TABLE public.study_materials TO eduintel_worker;

                    -- Academic & institution read access for parent progress report workers
                    GRANT SELECT ON TABLE
                        public.institutions,
                        public.users,
                        public.student_profiles,
                        public.exam_results,
                        public.attendance_records,
                        public.homework_submissions,
                        public.doubt_threads
                    TO eduintel_worker;

                    -- Observability & FinOps quota metering tables (RLS enforced)
                    GRANT SELECT, INSERT, UPDATE ON TABLE
                        public.tenant_ai_quotas,
                        public.tenant_daily_ai_usage,
                        public.tenant_daily_category_usage,
                        public.ai_token_reservations,
                        public.ai_provider_attempts
                    TO eduintel_worker;

                    GRANT SELECT ON TABLE
                        public.ai_pricing_versions,
                        public.ai_pricing_activations
                    TO eduintel_worker;

                    GRANT INSERT ON TABLE
                        public.llm_usage_logs,
                        public.agent_trace_logs
                    TO eduintel_worker;
                END IF;
            END $$;
            """
        )
    )

    # -------------------------------------------------------------------------
    # 3. Scoped PERMISSIVE RLS Policies for `eduintel_worker`
    #    (All existing AS RESTRICTIVE tenant-isolation policies remain enforced)
    # -------------------------------------------------------------------------
    op.execute(
        sa.text(
            """
            DO $$
            DECLARE
                v_tbl TEXT;
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'eduintel_worker') THEN
                    FOREACH v_tbl IN ARRAY ARRAY[
                        'study_materials',
                        'student_profiles',
                        'exam_results',
                        'attendance_records',
                        'homework_submissions',
                        'doubt_threads',
                        'tenant_ai_quotas',
                        'tenant_daily_ai_usage',
                        'tenant_daily_category_usage',
                        'ai_token_reservations',
                        'ai_provider_attempts',
                        'llm_usage_logs',
                        'agent_trace_logs'
                    ]
                    LOOP
                        EXECUTE format('DROP POLICY IF EXISTS worker_access_policy ON public.%I;', v_tbl);
                        EXECUTE format(
                            'CREATE POLICY worker_access_policy ON public.%I AS PERMISSIVE FOR ALL TO eduintel_worker USING (true) WITH CHECK (true);',
                            v_tbl
                        );
                    END LOOP;

                    DROP POLICY IF EXISTS pricing_versions_worker_read ON public.ai_pricing_versions;
                    CREATE POLICY pricing_versions_worker_read ON public.ai_pricing_versions
                        AS PERMISSIVE FOR SELECT TO eduintel_worker USING (true);

                    DROP POLICY IF EXISTS pricing_activations_worker_read ON public.ai_pricing_activations;
                    CREATE POLICY pricing_activations_worker_read ON public.ai_pricing_activations
                        AS PERMISSIVE FOR SELECT TO eduintel_worker USING (true);
                END IF;
            END $$;
            """
        )
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            """
            DO $$
            DECLARE
                v_tbl TEXT;
            BEGIN
                FOREACH v_tbl IN ARRAY ARRAY[
                    'study_materials',
                    'student_profiles',
                    'exam_results',
                    'attendance_records',
                    'homework_submissions',
                    'doubt_threads',
                    'tenant_ai_quotas',
                    'tenant_daily_ai_usage',
                    'tenant_daily_category_usage',
                    'ai_token_reservations',
                    'ai_provider_attempts',
                    'llm_usage_logs',
                    'agent_trace_logs'
                ]
                LOOP
                    EXECUTE format('DROP POLICY IF EXISTS worker_access_policy ON public.%I;', v_tbl);
                END LOOP;
                DROP POLICY IF EXISTS pricing_versions_worker_read ON public.ai_pricing_versions;
                DROP POLICY IF EXISTS pricing_activations_worker_read ON public.ai_pricing_activations;
            END $$;
            """
        )
    )

    op.execute(
        sa.text(
            """
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'eduintel_worker') THEN
                    REVOKE ALL ON TABLE
                        public.study_materials,
                        public.institutions,
                        public.users,
                        public.student_profiles,
                        public.exam_results,
                        public.attendance_records,
                        public.homework_submissions,
                        public.doubt_threads,
                        public.tenant_ai_quotas,
                        public.tenant_daily_ai_usage,
                        public.tenant_daily_category_usage,
                        public.ai_token_reservations,
                        public.ai_provider_attempts,
                        public.ai_pricing_versions,
                        public.ai_pricing_activations,
                        public.llm_usage_logs,
                        public.agent_trace_logs
                    FROM eduintel_worker;
                END IF;
            END $$;
            """
        )
    )

    op.drop_index("ix_study_materials_ingestion_job_id", table_name="study_materials")
    op.drop_constraint("ck_study_materials_ingestion_status", "study_materials", type_="check")
    op.drop_column("study_materials", "ingested_at")
    op.drop_column("study_materials", "ingestion_error")
    op.drop_column("study_materials", "ingestion_job_id")
    op.drop_column("study_materials", "ingestion_status")
