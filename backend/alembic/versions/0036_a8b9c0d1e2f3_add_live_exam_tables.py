"""add live exam tables

Revision ID: a8b9c0d1e2f3
Revises: f6a7b8c9d0e1
Create Date: 2026-12-16 09:30:00.000000

Phase 9 Step 9.6:
Creates multi-tenant `live_exams`, `live_exam_questions`, and `live_exam_submissions`
with FORCE ROW LEVEL SECURITY, command-specific split RLS policies, duplicate
submission uniqueness constraints, and composite tenant indexes.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "a8b9c0d1e2f3"
down_revision: str | None = "f6a7b8c9d0e1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LIVE_EXAM_TABLES = (
    "live_exams",
    "live_exam_questions",
    "live_exam_submissions",
)


def upgrade() -> None:
    op.create_table(
        "live_exams",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("institution_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("subject", sa.String(length=80), nullable=False),
        sa.Column("class_section", sa.String(length=32), nullable=False),
        sa.Column("duration_seconds", sa.Integer(), nullable=False),
        sa.Column(
            "status",
            sa.String(length=20),
            nullable=False,
            server_default=sa.text("'DRAFT'"),
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["institution_id"], ["institutions.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "duration_seconds BETWEEN 30 AND 14400",
            name="ck_live_exams_duration_bounds",
        ),
        sa.CheckConstraint(
            "status IN ('DRAFT', 'LIVE', 'ENDED')",
            name="ck_live_exams_status",
        ),
        sa.CheckConstraint(
            "started_at IS NULL OR ends_at IS NULL OR ends_at > started_at",
            name="ck_live_exams_window_order",
        ),
    )
    op.create_index("ix_live_exams_institution_id", "live_exams", ["institution_id"])
    op.create_index(
        "ix_live_exams_inst_section_status",
        "live_exams",
        ["institution_id", "class_section", "status"],
    )
    op.create_index("ix_live_exams_inst_created", "live_exams", ["institution_id", "created_at"])

    op.create_table(
        "live_exam_questions",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("institution_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("exam_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("question_order", sa.Integer(), nullable=False),
        sa.Column("prompt_text", sa.Text(), nullable=False),
        sa.Column("options_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("correct_option_index", sa.Integer(), nullable=False),
        sa.Column("marks", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["institution_id"], ["institutions.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["exam_id"], ["live_exams.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("exam_id", "question_order", name="uq_live_exam_question_order"),
        sa.CheckConstraint("question_order >= 1", name="ck_live_exam_questions_order_pos"),
        sa.CheckConstraint(
            "correct_option_index >= 0",
            name="ck_live_exam_questions_correct_idx_nonneg",
        ),
        sa.CheckConstraint("marks >= 1", name="ck_live_exam_questions_marks_pos"),
    )
    op.create_index(
        "ix_live_exam_questions_institution_id", "live_exam_questions", ["institution_id"]
    )
    op.create_index("ix_live_exam_questions_exam_id", "live_exam_questions", ["exam_id"])
    op.create_index(
        "ix_live_exam_questions_inst_exam",
        "live_exam_questions",
        ["institution_id", "exam_id", "question_order"],
    )

    op.create_table(
        "live_exam_submissions",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("institution_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("exam_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("question_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("student_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("selected_option_index", sa.Integer(), nullable=False),
        sa.Column("is_correct", sa.Boolean(), nullable=False),
        sa.Column("awarded_marks", sa.Integer(), nullable=False),
        sa.Column("client_submission_id", sa.String(length=64), nullable=True),
        sa.Column(
            "submitted_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["institution_id"], ["institutions.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["exam_id"], ["live_exams.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["question_id"], ["live_exam_questions.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["student_id"], ["users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "exam_id",
            "question_id",
            "student_id",
            name="uq_live_exam_submission_unique",
        ),
        sa.CheckConstraint(
            "selected_option_index >= 0",
            name="ck_live_exam_submissions_selected_nonneg",
        ),
        sa.CheckConstraint(
            "awarded_marks >= 0",
            name="ck_live_exam_submissions_marks_nonneg",
        ),
    )
    op.create_index(
        "ix_live_exam_submissions_institution_id", "live_exam_submissions", ["institution_id"]
    )
    op.create_index("ix_live_exam_submissions_exam_id", "live_exam_submissions", ["exam_id"])
    op.create_index(
        "ix_live_exam_submissions_question_id", "live_exam_submissions", ["question_id"]
    )
    op.create_index(
        "ix_live_exam_submissions_student_id", "live_exam_submissions", ["student_id"]
    )
    op.create_index(
        "ix_live_exam_submissions_inst_exam_student",
        "live_exam_submissions",
        ["institution_id", "exam_id", "student_id"],
    )
    op.create_index(
        "ix_live_exam_submissions_client_idem",
        "live_exam_submissions",
        ["institution_id", "student_id", "client_submission_id"],
        unique=True,
        postgresql_where=sa.text("client_submission_id IS NOT NULL"),
    )

    for tbl in _LIVE_EXAM_TABLES:
        op.execute(sa.text(f"ALTER TABLE public.{tbl} ENABLE ROW LEVEL SECURITY;"))
        op.execute(sa.text(f"ALTER TABLE public.{tbl} FORCE ROW LEVEL SECURITY;"))
        op.execute(sa.text(f"REVOKE ALL ON TABLE public.{tbl} FROM PUBLIC;"))

        op.execute(
            sa.text(
                f"""
                CREATE POLICY tenant_isolation_read_policy ON public.{tbl}
                AS PERMISSIVE
                FOR SELECT
                TO PUBLIC
                USING (
                    current_setting('app.is_platform_admin', true) = 'true'
                    OR institution_id = NULLIF(current_setting('app.current_institution_id', true), '')::uuid
                );
                """
            )
        )
        op.execute(
            sa.text(
                f"""
                CREATE POLICY tenant_isolation_insert_policy ON public.{tbl}
                AS PERMISSIVE
                FOR INSERT
                TO PUBLIC
                WITH CHECK (
                    institution_id = NULLIF(current_setting('app.current_institution_id', true), '')::uuid
                );
                """
            )
        )
        op.execute(
            sa.text(
                f"""
                CREATE POLICY tenant_isolation_update_policy ON public.{tbl}
                AS PERMISSIVE
                FOR UPDATE
                TO PUBLIC
                USING (
                    institution_id = NULLIF(current_setting('app.current_institution_id', true), '')::uuid
                )
                WITH CHECK (
                    institution_id = NULLIF(current_setting('app.current_institution_id', true), '')::uuid
                );
                """
            )
        )
        op.execute(
            sa.text(
                f"""
                CREATE POLICY tenant_isolation_delete_policy ON public.{tbl}
                AS PERMISSIVE
                FOR DELETE
                TO PUBLIC
                USING (
                    institution_id = NULLIF(current_setting('app.current_institution_id', true), '')::uuid
                );
                """
            )
        )
        op.execute(
            sa.text(
                f"""
                DO $$
                BEGIN
                  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'eduintel') THEN
                    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.{tbl} TO eduintel;
                  END IF;
                  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'eduintel_app') THEN
                    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.{tbl} TO eduintel_app;
                  END IF;
                END $$;
                """
            )
        )


def downgrade() -> None:
    for tbl in reversed(_LIVE_EXAM_TABLES):
        op.execute(sa.text(f"DROP POLICY IF EXISTS tenant_isolation_delete_policy ON public.{tbl};"))
        op.execute(sa.text(f"DROP POLICY IF EXISTS tenant_isolation_update_policy ON public.{tbl};"))
        op.execute(sa.text(f"DROP POLICY IF EXISTS tenant_isolation_insert_policy ON public.{tbl};"))
        op.execute(sa.text(f"DROP POLICY IF EXISTS tenant_isolation_read_policy ON public.{tbl};"))

    op.drop_index("ix_live_exam_submissions_client_idem", table_name="live_exam_submissions")
    op.drop_index(
        "ix_live_exam_submissions_inst_exam_student", table_name="live_exam_submissions"
    )
    op.drop_index("ix_live_exam_submissions_student_id", table_name="live_exam_submissions")
    op.drop_index("ix_live_exam_submissions_question_id", table_name="live_exam_submissions")
    op.drop_index("ix_live_exam_submissions_exam_id", table_name="live_exam_submissions")
    op.drop_index(
        "ix_live_exam_submissions_institution_id", table_name="live_exam_submissions"
    )
    op.drop_table("live_exam_submissions")

    op.drop_index("ix_live_exam_questions_inst_exam", table_name="live_exam_questions")
    op.drop_index("ix_live_exam_questions_exam_id", table_name="live_exam_questions")
    op.drop_index("ix_live_exam_questions_institution_id", table_name="live_exam_questions")
    op.drop_table("live_exam_questions")

    op.drop_index("ix_live_exams_inst_created", table_name="live_exams")
    op.drop_index("ix_live_exams_inst_section_status", table_name="live_exams")
    op.drop_index("ix_live_exams_institution_id", table_name="live_exams")
    op.drop_table("live_exams")
