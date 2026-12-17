"""add notifications table

Revision ID: b9c0d1e2f3a4
Revises: a8b9c0d1e2f3
Create Date: 2026-12-16 13:02:00.000000

Phase 9 Step 9.7:
Creates multi-tenant `notifications` table with FORCE ROW LEVEL SECURITY,
command-specific split RLS policies, partial unread & idempotency indexes,
and explicit `eduintel_app` table grants.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "b9c0d1e2f3a4"
down_revision: str | None = "a8b9c0d1e2f3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "notifications",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("institution_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("recipient_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("actor_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column(
            "severity",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'info'"),
        ),
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("target_url", sa.String(length=255), nullable=True),
        sa.Column("metadata_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("idempotency_key", sa.String(length=96), nullable=True),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["institution_id"], ["institutions.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["recipient_user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["actor_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "category IN ('attendance', 'timetable', 'announcement', 'assignment', 'grading', 'exam', 'system')",
            name="ck_notifications_category",
        ),
        sa.CheckConstraint(
            "severity IN ('info', 'warning', 'urgent')",
            name="ck_notifications_severity",
        ),
    )
    op.create_index("ix_notifications_institution_id", "notifications", ["institution_id"])
    op.create_index("ix_notifications_recipient_user_id", "notifications", ["recipient_user_id"])
    op.create_index(
        "ix_notifications_inst_recipient_created",
        "notifications",
        ["institution_id", "recipient_user_id", "created_at"],
    )
    op.create_index(
        "ix_notifications_inst_recipient_unread",
        "notifications",
        ["institution_id", "recipient_user_id"],
        postgresql_where=sa.text("read_at IS NULL"),
    )
    op.create_index(
        "uq_notifications_inst_recipient_idem",
        "notifications",
        ["institution_id", "recipient_user_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )

    op.execute(sa.text("ALTER TABLE public.notifications ENABLE ROW LEVEL SECURITY;"))
    op.execute(sa.text("ALTER TABLE public.notifications FORCE ROW LEVEL SECURITY;"))
    op.execute(sa.text("REVOKE ALL ON TABLE public.notifications FROM PUBLIC;"))

    op.execute(
        sa.text(
            """
            CREATE POLICY tenant_isolation_read_policy ON public.notifications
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
            """
            CREATE POLICY tenant_isolation_insert_policy ON public.notifications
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
            """
            CREATE POLICY tenant_isolation_update_policy ON public.notifications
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
            """
            CREATE POLICY tenant_isolation_delete_policy ON public.notifications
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
            """
            DO $$
            BEGIN
              IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'eduintel') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.notifications TO eduintel;
              END IF;
              IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'eduintel_app') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.notifications TO eduintel_app;
              END IF;
            END $$;
            """
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DROP POLICY IF EXISTS tenant_isolation_delete_policy ON public.notifications;"))
    op.execute(sa.text("DROP POLICY IF EXISTS tenant_isolation_update_policy ON public.notifications;"))
    op.execute(sa.text("DROP POLICY IF EXISTS tenant_isolation_insert_policy ON public.notifications;"))
    op.execute(sa.text("DROP POLICY IF EXISTS tenant_isolation_read_policy ON public.notifications;"))

    op.drop_index("uq_notifications_inst_recipient_idem", table_name="notifications")
    op.drop_index("ix_notifications_inst_recipient_unread", table_name="notifications")
    op.drop_index("ix_notifications_inst_recipient_created", table_name="notifications")
    op.drop_index("ix_notifications_recipient_user_id", table_name="notifications")
    op.drop_index("ix_notifications_institution_id", table_name="notifications")
    op.drop_table("notifications")
