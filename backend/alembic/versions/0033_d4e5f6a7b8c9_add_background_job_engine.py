"""add background job engine tables, RLS, roles, and SECURITY DEFINER functions

Revision ID: d4e5f6a7b8c9
Revises: c3d4e5f6a7b8
Create Date: 2026-12-03 08:35:00.000000

Phase 6 Step 6.2:
- Creates `background_jobs`, `job_outbox` (`BIGINT GENERATED ALWAYS AS IDENTITY`),
  and `job_attempts` with tenant isolation indexes and split RLS policies.
- Provisions/hardens separated roles (`eduintel_job_definer`, `eduintel_dispatcher`,
  `eduintel_worker`, `eduintel_reaper`) with zero cross-role escalation.
- Installs the five frozen `SECURITY DEFINER` PL/pgSQL functions obeying the
  canonical `background_jobs -> job_outbox` lock hierarchy and dual-key fencing.
- Executes fail-fast ownership preflight checks before temporary schema `CREATE`
  grants, transfers ownership to `eduintel_job_definer`, revokes `PUBLIC` / `eduintel_app`
  execution, grants surgical execution privileges, and locks `pg_default_acl`.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d4e5f6a7b8c9"
down_revision: str | None = "c3d4e5f6a7b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JOB_TABLES = ("background_jobs", "job_outbox", "job_attempts")


def upgrade() -> None:
    # -------------------------------------------------------------------------
    # 1. Pre-Flight Role Separation & Non-Mutating Role Provisioning
    # -------------------------------------------------------------------------
    op.execute(
        sa.text(
            """
            DO $$
            DECLARE
                v_is_super BOOLEAN;
                v_can_create_role BOOLEAN;
                v_role TEXT;
            BEGIN
                IF current_user = 'eduintel_app' THEN
                    RAISE EXCEPTION
                        'FATAL (Phase 6.2): Migration 0033 must run as migration/owner role, NEVER as eduintel_app.'
                        USING ERRCODE = '42501';
                END IF;

                SELECT rolsuper, rolcreaterole
                INTO v_is_super, v_can_create_role
                FROM pg_roles
                WHERE rolname = current_user;

                -- Ensure eduintel_job_definer exists and has strict attributes (NOLOGIN, BYPASSRLS)
                IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'eduintel_job_definer') THEN
                    IF NOT (v_is_super OR v_can_create_role) THEN
                        RAISE EXCEPTION
                            'DEPLOYMENT PREREQUISITE MISSING (Phase 6.2): Role "eduintel_job_definer" does not exist and current_user "%" cannot create roles.',
                            current_user USING ERRCODE = '42501';
                    END IF;
                    CREATE ROLE eduintel_job_definer WITH NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT BYPASSRLS;
                ELSE
                    IF v_is_super OR v_can_create_role THEN
                        ALTER ROLE eduintel_job_definer WITH NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT BYPASSRLS;
                    END IF;
                END IF;

                -- Ensure daemon login roles exist with least-privilege attributes
                FOREACH v_role IN ARRAY ARRAY['eduintel_dispatcher', 'eduintel_worker', 'eduintel_reaper']
                LOOP
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = v_role) THEN
                        IF NOT (v_is_super OR v_can_create_role) THEN
                            RAISE EXCEPTION
                                'DEPLOYMENT PREREQUISITE MISSING (Phase 6.2): Role "%" does not exist and current_user "%" cannot create roles.',
                                v_role, current_user USING ERRCODE = '42501';
                        END IF;
                        EXECUTE format(
                            'CREATE ROLE %I WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;',
                            v_role
                        );
                    ELSE
                        IF v_is_super OR v_can_create_role THEN
                            EXECUTE format(
                                'ALTER ROLE %I WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;',
                                v_role
                            );
                        END IF;
                    END IF;
                END LOOP;

                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'eduintel_app') AND (v_is_super OR v_can_create_role) THEN
                    ALTER ROLE eduintel_app WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
                END IF;
            END $$;
            """
        )
    )

    # Strip any direct membership in eduintel_job_definer from application/daemon roles
    op.execute(
        sa.text(
            "REVOKE eduintel_job_definer FROM eduintel_app, eduintel_dispatcher, eduintel_worker, eduintel_reaper;"
        )
    )

    # -------------------------------------------------------------------------
    # 2. Create Tables: background_jobs, job_outbox, job_attempts
    # -------------------------------------------------------------------------
    op.create_table(
        "background_jobs",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "institution_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("institutions.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("job_type", sa.String(length=100), nullable=False),
        sa.Column("queue_name", sa.String(length=100), nullable=False, server_default=sa.text("'default'")),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("status", sa.String(length=50), nullable=False, server_default=sa.text("'PENDING'")),
        sa.Column("idempotency_key", sa.String(length=255), nullable=True),
        sa.Column("dispatch_token", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("dispatch_generation", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default=sa.text("3")),
        sa.Column("backoff_base_seconds", sa.Integer(), nullable=False, server_default=sa.text("10")),
        sa.Column("locked_by", sa.String(length=120), nullable=True),
        sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lock_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("queued_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_dispatched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_summary", sa.Text(), nullable=True),
        sa.Column("result_summary", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("created_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.CheckConstraint(
            "status IN ('PENDING', 'DISPATCHING', 'QUEUED', 'PROCESSING', 'RETRYING', 'COMPLETED', 'FAILED', 'CANCELLED')",
            name="ck_background_jobs_status",
        ),
        sa.CheckConstraint("attempt_count >= 0", name="ck_background_jobs_attempt_count_nonneg"),
        sa.CheckConstraint("max_attempts >= 1", name="ck_background_jobs_max_attempts_pos"),
        sa.CheckConstraint("backoff_base_seconds >= 1", name="ck_background_jobs_backoff_pos"),
    )

    op.create_index("ix_background_jobs_inst_status_created", "background_jobs", ["institution_id", "status", "created_at"])
    op.create_index(
        "ix_background_jobs_processing_lock_exp",
        "background_jobs",
        ["lock_expires_at"],
        postgresql_where=sa.text("status = 'PROCESSING'"),
    )
    op.create_index(
        "ix_background_jobs_queued_at",
        "background_jobs",
        ["queued_at"],
        postgresql_where=sa.text("status = 'QUEUED'"),
    )
    op.create_index(
        "uq_background_jobs_active_idempotency",
        "background_jobs",
        ["institution_id", "job_type", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL AND status NOT IN ('FAILED', 'CANCELLED')"),
    )

    op.create_table(
        "job_outbox",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column(
            "job_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("background_jobs.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "institution_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("institutions.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("queue_name", sa.String(length=100), nullable=False, server_default=sa.text("'default'")),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("status", sa.String(length=50), nullable=False, server_default=sa.text("'READY'")),
        sa.Column("claim_token", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("claim_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("scheduled_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.CheckConstraint("status IN ('READY', 'CLAIMED')", name="ck_job_outbox_status"),
    )

    op.create_index("ix_job_outbox_scheduled_id", "job_outbox", ["scheduled_at", "id"])
    op.create_index("ix_job_outbox_institution_id", "job_outbox", ["institution_id"])

    op.create_table(
        "job_attempts",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "job_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("background_jobs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "institution_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("institutions.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("worker_id", sa.String(length=120), nullable=False),
        sa.Column("status", sa.String(length=50), nullable=False, server_default=sa.text("'RUNNING'")),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("execution_duration_ms", sa.Float(), nullable=True),
        sa.CheckConstraint("status IN ('RUNNING', 'COMPLETED', 'FAILED')", name="ck_job_attempts_status"),
        sa.UniqueConstraint("job_id", "attempt_number", name="uq_job_attempts_job_attempt_num"),
    )

    op.create_index("ix_job_attempts_inst_job", "job_attempts", ["institution_id", "job_id"])

    # -------------------------------------------------------------------------
    # 3. Row-Level Security (FORCE RLS + Command-Specific Policies)
    # -------------------------------------------------------------------------
    for tbl in JOB_TABLES:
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

    # Grant RLS-scoped DML permissions to eduintel_app and eduintel_worker
    op.execute(sa.text("GRANT SELECT, INSERT, UPDATE ON TABLE public.background_jobs TO eduintel_app;"))
    op.execute(sa.text("GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.job_outbox TO eduintel_app;"))
    op.execute(sa.text("GRANT SELECT ON TABLE public.job_attempts TO eduintel_app;"))

    op.execute(sa.text("GRANT SELECT, UPDATE ON TABLE public.background_jobs TO eduintel_worker;"))
    op.execute(sa.text("GRANT SELECT, INSERT, UPDATE ON TABLE public.job_outbox TO eduintel_worker;"))
    op.execute(sa.text("GRANT SELECT, INSERT, UPDATE ON TABLE public.job_attempts TO eduintel_worker;"))

    # Revoke direct table and sequence access from dispatcher/reaper/PUBLIC
    op.execute(
        sa.text(
            "REVOKE ALL ON TABLE public.background_jobs, public.job_outbox, public.job_attempts "
            "FROM eduintel_dispatcher, eduintel_reaper, PUBLIC;"
        )
    )
    op.execute(
        sa.text(
            """
            DO $$
            DECLARE
                v_seq TEXT;
            BEGIN
                v_seq := pg_get_serial_sequence('public.job_outbox', 'id');
                IF v_seq IS NOT NULL THEN
                    EXECUTE format('REVOKE ALL ON SEQUENCE %s FROM PUBLIC, eduintel_dispatcher, eduintel_reaper;', v_seq);
                    EXECUTE format('GRANT USAGE, SELECT ON SEQUENCE %s TO eduintel_job_definer;', v_seq);
                END IF;
            END $$;
            """
        )
    )

    # Grant least-privilege table permissions to function owner eduintel_job_definer
    op.execute(sa.text("GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.background_jobs TO eduintel_job_definer;"))
    op.execute(sa.text("GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.job_outbox TO eduintel_job_definer;"))
    op.execute(sa.text("GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.job_attempts TO eduintel_job_definer;"))

    # -------------------------------------------------------------------------
    # 4. Create the Five SECURITY DEFINER PL/pgSQL Engine Functions
    #    Universal Lock Hierarchy: background_jobs -> job_outbox
    # -------------------------------------------------------------------------
    op.execute(
        sa.text(
            """
            CREATE OR REPLACE FUNCTION public.fn_claim_outbox_batch(
                p_batch_size INT,
                p_lease_duration INTERVAL,
                p_claim_token UUID
            )
            RETURNS TABLE (
                outbox_id BIGINT,
                job_id UUID,
                institution_id UUID,
                queue_name VARCHAR(100),
                payload JSONB,
                dispatch_token UUID,
                dispatch_generation INT
            )
            LANGUAGE plpgsql
            SECURITY DEFINER
            SET search_path = public, pg_temp
            AS $$
            DECLARE
                v_now TIMESTAMPTZ := clock_timestamp();
            BEGIN
                RETURN QUERY
                WITH candidate_outbox AS (
                    SELECT o.id AS outbox_id, o.job_id, o.status AS outbox_status, o.claim_expires_at
                    FROM public.job_outbox o
                    WHERE o.scheduled_at <= v_now
                      AND (
                          o.status = 'READY'
                          OR (o.status = 'CLAIMED' AND o.claim_expires_at <= v_now)
                      )
                    ORDER BY o.scheduled_at ASC, o.id ASC
                    LIMIT p_batch_size
                ),
                locked_jobs AS (
                    SELECT j.id, j.institution_id, j.queue_name, j.payload, j.dispatch_generation
                    FROM public.background_jobs j
                    JOIN candidate_outbox co ON co.job_id = j.id
                    WHERE (
                        j.status IN ('PENDING', 'RETRYING')
                        OR (j.status = 'DISPATCHING' AND co.outbox_status = 'CLAIMED' AND co.claim_expires_at <= v_now)
                    )
                    ORDER BY j.id ASC
                    FOR UPDATE OF j SKIP LOCKED
                ),
                locked_outbox AS (
                    SELECT o.id AS outbox_id, o.job_id, lj.institution_id, lj.queue_name, lj.payload, lj.dispatch_generation
                    FROM public.job_outbox o
                    JOIN locked_jobs lj ON lj.id = o.job_id
                    WHERE (
                        o.status = 'READY'
                        OR (o.status = 'CLAIMED' AND o.claim_expires_at <= v_now)
                    )
                    ORDER BY o.id ASC
                    FOR UPDATE OF o
                ),
                fresh_tokens AS (
                    SELECT
                        lo.outbox_id,
                        lo.job_id,
                        lo.institution_id,
                        lo.queue_name,
                        lo.payload,
                        gen_random_uuid() AS new_dispatch_token,
                        COALESCE(lo.dispatch_generation, 0) + 1 AS new_dispatch_generation
                    FROM locked_outbox lo
                ),
                updated_jobs AS (
                    UPDATE public.background_jobs j
                    SET status = 'DISPATCHING',
                        dispatch_token = ft.new_dispatch_token,
                        dispatch_generation = ft.new_dispatch_generation,
                        last_dispatched_at = v_now,
                        updated_at = v_now
                    FROM fresh_tokens ft
                    WHERE j.id = ft.job_id
                    RETURNING j.id
                ),
                updated_outbox AS (
                    UPDATE public.job_outbox o
                    SET status = 'CLAIMED',
                        claim_token = p_claim_token,
                        claim_expires_at = v_now + p_lease_duration,
                        claimed_at = v_now
                    FROM fresh_tokens ft
                    WHERE o.id = ft.outbox_id
                    RETURNING o.id
                )
                SELECT
                    ft.outbox_id,
                    ft.job_id,
                    ft.institution_id,
                    ft.queue_name,
                    ft.payload,
                    ft.new_dispatch_token,
                    ft.new_dispatch_generation
                FROM fresh_tokens ft
                JOIN updated_jobs uj ON uj.id = ft.job_id
                JOIN updated_outbox uo ON uo.id = ft.outbox_id;
            END;
            $$;
            """
        )
    )

    op.execute(
        sa.text(
            """
            CREATE OR REPLACE FUNCTION public.fn_acknowledge_outbox_batch(
                p_claim_token UUID,
                p_outbox_ids BIGINT[],
                p_dispatch_tokens UUID[]
            )
            RETURNS TABLE (
                outbox_id BIGINT,
                job_id UUID
            )
            LANGUAGE plpgsql
            SECURITY DEFINER
            SET search_path = public, pg_temp
            AS $$
            DECLARE
                v_now TIMESTAMPTZ := clock_timestamp();
            BEGIN
                IF cardinality(p_outbox_ids) = 0 OR cardinality(p_outbox_ids) <> cardinality(p_dispatch_tokens) THEN
                    RETURN;
                END IF;

                RETURN QUERY
                WITH ack_inputs AS (
                    SELECT u.outbox_id, u.dispatch_token
                    FROM unnest(p_outbox_ids, p_dispatch_tokens) AS u(outbox_id, dispatch_token)
                ),
                candidate_targets AS (
                    SELECT o.id AS outbox_id, o.job_id, a.dispatch_token
                    FROM public.job_outbox o
                    JOIN ack_inputs a ON a.outbox_id = o.id
                    WHERE o.claim_token = p_claim_token
                      AND o.claim_expires_at > v_now
                ),
                locked_jobs AS (
                    SELECT j.id AS job_id, ct.outbox_id
                    FROM public.background_jobs j
                    JOIN candidate_targets ct ON ct.job_id = j.id
                    WHERE j.status = 'DISPATCHING'
                      AND j.dispatch_token = ct.dispatch_token
                    ORDER BY j.id ASC
                    FOR UPDATE OF j
                ),
                locked_outbox AS (
                    SELECT o.id AS outbox_id, o.job_id
                    FROM public.job_outbox o
                    JOIN locked_jobs lj ON lj.outbox_id = o.id
                    WHERE o.claim_token = p_claim_token
                      AND o.claim_expires_at > v_now
                    ORDER BY o.id ASC
                    FOR UPDATE OF o
                ),
                deleted_outbox AS (
                    DELETE FROM public.job_outbox o
                    USING locked_outbox lo
                    WHERE o.id = lo.outbox_id
                    RETURNING o.id AS outbox_id, o.job_id
                ),
                updated_jobs AS (
                    UPDATE public.background_jobs j
                    SET status = 'QUEUED',
                        queued_at = v_now,
                        updated_at = v_now
                    FROM locked_outbox lo
                    WHERE j.id = lo.job_id
                    RETURNING j.id AS job_id
                )
                SELECT d.outbox_id, d.job_id
                FROM deleted_outbox d
                JOIN updated_jobs u ON u.job_id = d.job_id;
            END;
            $$;
            """
        )
    )

    op.execute(
        sa.text(
            """
            CREATE OR REPLACE FUNCTION public.fn_resolve_and_claim_job(
                p_job_id UUID,
                p_dispatch_token UUID,
                p_worker_id VARCHAR(120),
                p_execution_timeout INTERVAL
            )
            RETURNS TABLE (
                job_id UUID,
                institution_id UUID,
                job_type VARCHAR(100),
                payload JSONB,
                attempt_number INT,
                attempt_id UUID
            )
            LANGUAGE plpgsql
            SECURITY DEFINER
            SET search_path = public, pg_temp
            AS $$
            DECLARE
                v_now TIMESTAMPTZ := clock_timestamp();
                v_target_job RECORD;
                v_attempt_id UUID := gen_random_uuid();
                v_attempt_num INT;
            BEGIN
                SELECT j.id, j.institution_id, j.job_type, j.payload, j.status, j.dispatch_token, j.attempt_count
                INTO v_target_job
                FROM public.background_jobs j
                WHERE j.id = p_job_id
                FOR UPDATE;

                IF NOT FOUND THEN
                    RETURN;
                END IF;

                IF v_target_job.dispatch_token IS DISTINCT FROM p_dispatch_token THEN
                    RETURN;
                END IF;

                IF v_target_job.status NOT IN ('QUEUED', 'DISPATCHING') THEN
                    RETURN;
                END IF;

                DELETE FROM public.job_outbox WHERE job_outbox.job_id = p_job_id;

                v_attempt_num := v_target_job.attempt_count + 1;

                UPDATE public.background_jobs
                SET status = 'PROCESSING',
                    attempt_count = v_attempt_num,
                    dispatch_token = NULL,
                    locked_by = p_worker_id,
                    locked_at = v_now,
                    lock_expires_at = v_now + p_execution_timeout,
                    started_at = COALESCE(started_at, v_now),
                    updated_at = v_now
                WHERE id = p_job_id;

                INSERT INTO public.job_attempts (
                    id, job_id, institution_id, attempt_number, worker_id, status, started_at
                ) VALUES (
                    v_attempt_id, p_job_id, v_target_job.institution_id, v_attempt_num, p_worker_id, 'RUNNING', v_now
                );

                RETURN QUERY
                SELECT
                    v_target_job.id,
                    v_target_job.institution_id,
                    v_target_job.job_type,
                    v_target_job.payload,
                    v_attempt_num,
                    v_attempt_id;
            END;
            $$;
            """
        )
    )

    op.execute(
        sa.text(
            """
            CREATE OR REPLACE FUNCTION public.fn_reap_stale_jobs_batch(
                p_batch_size INT
            )
            RETURNS TABLE (
                reaped_job_id UUID,
                new_status VARCHAR(50),
                attempt_count INT
            )
            LANGUAGE plpgsql
            SECURITY DEFINER
            SET search_path = public, pg_temp
            AS $$
            DECLARE
                v_now TIMESTAMPTZ := clock_timestamp();
                r RECORD;
                v_is_terminal BOOLEAN;
                v_backoff_sec INT;
                v_next_retry TIMESTAMPTZ;
            BEGIN
                FOR r IN
                    SELECT j.id, j.institution_id, j.queue_name, j.payload, j.attempt_count, j.max_attempts,
                           j.backoff_base_seconds, j.locked_by, j.locked_at
                    FROM public.background_jobs j
                    WHERE j.status = 'PROCESSING'
                      AND j.lock_expires_at <= v_now
                    ORDER BY j.id ASC
                    LIMIT p_batch_size
                    FOR UPDATE OF j SKIP LOCKED
                LOOP
                    v_is_terminal := (r.attempt_count >= r.max_attempts);

                    UPDATE public.job_attempts
                    SET status = 'FAILED',
                        error_message = 'Worker execution lease expired (reaped by system)',
                        ended_at = v_now,
                        execution_duration_ms = EXTRACT(EPOCH FROM (v_now - started_at)) * 1000
                    WHERE job_id = r.id
                      AND attempt_number = r.attempt_count
                      AND status = 'RUNNING';

                    IF v_is_terminal THEN
                        UPDATE public.background_jobs
                        SET status = 'FAILED',
                            failed_at = v_now,
                            completed_at = v_now,
                            locked_by = NULL,
                            locked_at = NULL,
                            lock_expires_at = NULL,
                            error_summary = 'Worker execution lease expired after max attempts',
                            updated_at = v_now
                        WHERE id = r.id;

                        reaped_job_id := r.id;
                        new_status := 'FAILED';
                        attempt_count := r.attempt_count;
                        RETURN NEXT;
                    ELSE
                        v_backoff_sec := r.backoff_base_seconds * (1 << LEAST(GREATEST(r.attempt_count - 1, 0), 10));
                        v_next_retry := v_now + (v_backoff_sec * INTERVAL '1 second');

                        UPDATE public.background_jobs
                        SET status = 'RETRYING',
                            next_retry_at = v_next_retry,
                            locked_by = NULL,
                            locked_at = NULL,
                            lock_expires_at = NULL,
                            updated_at = v_now
                        WHERE id = r.id;

                        INSERT INTO public.job_outbox (
                            job_id, institution_id, queue_name, payload, status, scheduled_at
                        ) VALUES (
                            r.id, r.institution_id, r.queue_name, r.payload, 'READY', v_next_retry
                        )
                        ON CONFLICT (job_id) DO UPDATE
                        SET status = 'READY',
                            claim_token = NULL,
                            claim_expires_at = NULL,
                            scheduled_at = EXCLUDED.scheduled_at
                        WHERE job_outbox.status = 'READY'
                           OR job_outbox.claim_expires_at <= v_now;

                        reaped_job_id := r.id;
                        new_status := 'RETRYING';
                        attempt_count := r.attempt_count;
                        RETURN NEXT;
                    END IF;
                END LOOP;
            END;
            $$;
            """
        )
    )

    op.execute(
        sa.text(
            """
            CREATE OR REPLACE FUNCTION public.fn_reap_lost_queued_jobs_batch(
                p_lost_threshold INTERVAL,
                p_batch_size INT
            )
            RETURNS TABLE (
                recovered_job_id UUID,
                new_status VARCHAR(50)
            )
            LANGUAGE plpgsql
            SECURITY DEFINER
            SET search_path = public, pg_temp
            AS $$
            DECLARE
                v_now TIMESTAMPTZ := clock_timestamp();
                r RECORD;
                v_is_terminal BOOLEAN;
            BEGIN
                FOR r IN
                    SELECT j.id, j.institution_id, j.queue_name, j.payload, j.attempt_count, j.max_attempts
                    FROM public.background_jobs j
                    WHERE j.status = 'QUEUED'
                      AND j.queued_at <= v_now - p_lost_threshold
                    ORDER BY j.id ASC
                    LIMIT p_batch_size
                    FOR UPDATE OF j SKIP LOCKED
                LOOP
                    v_is_terminal := (r.attempt_count >= r.max_attempts);

                    IF v_is_terminal THEN
                        UPDATE public.background_jobs
                        SET status = 'FAILED',
                            failed_at = v_now,
                            completed_at = v_now,
                            error_summary = 'Queued message lost in broker after max attempts',
                            updated_at = v_now
                        WHERE id = r.id;

                        recovered_job_id := r.id;
                        new_status := 'FAILED';
                        RETURN NEXT;
                    ELSE
                        UPDATE public.background_jobs
                        SET status = 'RETRYING',
                            queued_at = NULL,
                            updated_at = v_now
                        WHERE id = r.id;

                        INSERT INTO public.job_outbox (
                            job_id, institution_id, queue_name, payload, status, scheduled_at
                        ) VALUES (
                            r.id, r.institution_id, r.queue_name, r.payload, 'READY', v_now
                        )
                        ON CONFLICT (job_id) DO UPDATE
                        SET status = 'READY',
                            claim_token = NULL,
                            claim_expires_at = NULL,
                            scheduled_at = EXCLUDED.scheduled_at
                        WHERE job_outbox.status = 'READY'
                           OR job_outbox.claim_expires_at <= v_now;

                        recovered_job_id := r.id;
                        new_status := 'RETRYING';
                        RETURN NEXT;
                    END IF;
                END LOOP;
            END;
            $$;
            """
        )
    )

    # -------------------------------------------------------------------------
    # 5. Fail-Fast Ownership Preflight, Transfer & Surgical Privileges
    # -------------------------------------------------------------------------
    op.execute(
        sa.text(
            """
            DO $$
            DECLARE
                v_is_superuser BOOLEAN;
                v_can_set_role BOOLEAN;
                v_missing_funcs TEXT[];
                v_lacks_function_authority BOOLEAN;
            BEGIN
                SELECT rolsuper INTO v_is_superuser FROM pg_roles WHERE rolname = current_user;

                -- Step 1: Verify migration executor can SET ROLE to eduintel_job_definer
                IF NOT v_is_superuser THEN
                    SELECT pg_has_role(current_user, 'eduintel_job_definer', 'SET') INTO v_can_set_role;
                    IF NOT v_can_set_role THEN
                        RAISE EXCEPTION
                            'DEPLOYMENT PREREQUISITE FAILURE: Migration executor "%" cannot SET ROLE to "eduintel_job_definer".',
                            current_user USING ERRCODE = '42501';
                    END IF;
                END IF;

                -- Step 2: Verify migration executor holds USAGE authority over existing function owners
                IF NOT v_is_superuser THEN
                    SELECT EXISTS (
                        SELECT 1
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
                          AND NOT (
                              p.proowner = (SELECT oid FROM pg_roles WHERE rolname = current_user)
                              OR pg_has_role(current_user, p.proowner, 'USAGE')
                          )
                    ) INTO v_lacks_function_authority;

                    IF v_lacks_function_authority THEN
                        RAISE EXCEPTION
                            'DEPLOYMENT PREREQUISITE FAILURE: Migration executor "%" lacks USAGE authority over existing function owner.',
                            current_user USING ERRCODE = '42501';
                    END IF;
                END IF;

                -- Step 3: Verify all five exact target functions exist before granting CREATE
                SELECT array_agg(sig) INTO v_missing_funcs
                FROM (
                    VALUES
                        ('public.fn_claim_outbox_batch(INT, INTERVAL, UUID)'),
                        ('public.fn_acknowledge_outbox_batch(UUID, BIGINT[], UUID[])'),
                        ('public.fn_resolve_and_claim_job(UUID, UUID, VARCHAR, INTERVAL)'),
                        ('public.fn_reap_stale_jobs_batch(INT)'),
                        ('public.fn_reap_lost_queued_jobs_batch(INTERVAL, INT)')
                ) AS t(sig)
                WHERE to_regprocedure(sig) IS NULL;

                IF v_missing_funcs IS NOT NULL AND cardinality(v_missing_funcs) > 0 THEN
                    RAISE EXCEPTION
                        'DEPLOYMENT PREREQUISITE FAILURE: Missing target function(s): %',
                        array_to_string(v_missing_funcs, ', ') USING ERRCODE = '42883';
                END IF;
            END $$;
            """
        )
    )

    # Step 4: Grant temporary CREATE + USAGE on schema public to eduintel_job_definer
    op.execute(sa.text("GRANT CREATE, USAGE ON SCHEMA public TO eduintel_job_definer;"))

    # Step 5: Transfer ownership of all five functions
    op.execute(sa.text("ALTER FUNCTION public.fn_claim_outbox_batch(INT, INTERVAL, UUID) OWNER TO eduintel_job_definer;"))
    op.execute(sa.text("ALTER FUNCTION public.fn_acknowledge_outbox_batch(UUID, BIGINT[], UUID[]) OWNER TO eduintel_job_definer;"))
    op.execute(sa.text("ALTER FUNCTION public.fn_resolve_and_claim_job(UUID, UUID, VARCHAR, INTERVAL) OWNER TO eduintel_job_definer;"))
    op.execute(sa.text("ALTER FUNCTION public.fn_reap_stale_jobs_batch(INT) OWNER TO eduintel_job_definer;"))
    op.execute(sa.text("ALTER FUNCTION public.fn_reap_lost_queued_jobs_batch(INTERVAL, INT) OWNER TO eduintel_job_definer;"))

    # Step 6: Revoke temporary CREATE from eduintel_job_definer, retaining USAGE strictly
    op.execute(sa.text("REVOKE CREATE ON SCHEMA public FROM eduintel_job_definer;"))
    op.execute(sa.text("GRANT USAGE ON SCHEMA public TO eduintel_job_definer;"))

    # Step 7: Post-condition verification on schema public
    op.execute(
        sa.text(
            """
            DO $$
            BEGIN
                IF NOT has_schema_privilege('eduintel_job_definer', 'public', 'USAGE')
                   OR has_schema_privilege('eduintel_job_definer', 'public', 'CREATE') THEN
                    RAISE EXCEPTION 'FATAL: Schema privilege post-condition failed for eduintel_job_definer.'
                        USING ERRCODE = '42501';
                END IF;
            END $$;
            """
        )
    )

    # Schema USAGE for daemon roles (no CREATE)
    op.execute(sa.text("REVOKE CREATE ON SCHEMA public FROM eduintel_dispatcher, eduintel_worker, eduintel_reaper;"))
    op.execute(sa.text("GRANT USAGE ON SCHEMA public TO eduintel_dispatcher, eduintel_worker, eduintel_reaper;"))

    # Revoke EXECUTE from PUBLIC & eduintel_app; grant surgically to daemon roles
    for sig, grantee in (
        ("public.fn_claim_outbox_batch(INT, INTERVAL, UUID)", "eduintel_dispatcher"),
        ("public.fn_acknowledge_outbox_batch(UUID, BIGINT[], UUID[])", "eduintel_dispatcher"),
        ("public.fn_resolve_and_claim_job(UUID, UUID, VARCHAR, INTERVAL)", "eduintel_worker"),
        ("public.fn_reap_stale_jobs_batch(INT)", "eduintel_reaper"),
        ("public.fn_reap_lost_queued_jobs_batch(INTERVAL, INT)", "eduintel_reaper"),
    ):
        op.execute(sa.text(f"REVOKE ALL ON FUNCTION {sig} FROM PUBLIC, eduintel_app;"))
        op.execute(sa.text(f"GRANT EXECUTE ON FUNCTION {sig} TO {grantee};"))

    # Lock default privileges on functions for owner & migration executor
    for stmt in (
        "ALTER DEFAULT PRIVILEGES FOR ROLE eduintel_job_definer IN SCHEMA public REVOKE ALL ON FUNCTIONS FROM PUBLIC, eduintel_app;",
        "ALTER DEFAULT PRIVILEGES FOR ROLE eduintel_job_definer REVOKE ALL ON FUNCTIONS FROM PUBLIC, eduintel_app;",
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON FUNCTIONS FROM PUBLIC, eduintel_app;",
        "ALTER DEFAULT PRIVILEGES REVOKE ALL ON FUNCTIONS FROM PUBLIC, eduintel_app;",
    ):
        op.execute(sa.text(stmt))


def downgrade() -> None:
    op.execute(sa.text("DROP FUNCTION IF EXISTS public.fn_reap_lost_queued_jobs_batch(INTERVAL, INT);"))
    op.execute(sa.text("DROP FUNCTION IF EXISTS public.fn_reap_stale_jobs_batch(INT);"))
    op.execute(sa.text("DROP FUNCTION IF EXISTS public.fn_resolve_and_claim_job(UUID, UUID, VARCHAR, INTERVAL);"))
    op.execute(sa.text("DROP FUNCTION IF EXISTS public.fn_acknowledge_outbox_batch(UUID, BIGINT[], UUID[]);"))
    op.execute(sa.text("DROP FUNCTION IF EXISTS public.fn_claim_outbox_batch(INT, INTERVAL, UUID);"))

    for tbl in reversed(JOB_TABLES):
        op.execute(sa.text(f"DROP POLICY IF EXISTS tenant_isolation_delete_policy ON public.{tbl};"))
        op.execute(sa.text(f"DROP POLICY IF EXISTS tenant_isolation_update_policy ON public.{tbl};"))
        op.execute(sa.text(f"DROP POLICY IF EXISTS tenant_isolation_insert_policy ON public.{tbl};"))
        op.execute(sa.text(f"DROP POLICY IF EXISTS tenant_isolation_read_policy ON public.{tbl};"))

    op.drop_index("ix_job_attempts_inst_job", table_name="job_attempts")
    op.drop_table("job_attempts")

    op.drop_index("ix_job_outbox_institution_id", table_name="job_outbox")
    op.drop_index("ix_job_outbox_scheduled_id", table_name="job_outbox")
    op.drop_table("job_outbox")

    op.drop_index("uq_background_jobs_active_idempotency", table_name="background_jobs")
    op.drop_index("ix_background_jobs_queued_at", table_name="background_jobs")
    op.drop_index("ix_background_jobs_processing_lock_exp", table_name="background_jobs")
    op.drop_index("ix_background_jobs_inst_status_created", table_name="background_jobs")
    op.drop_table("background_jobs")
