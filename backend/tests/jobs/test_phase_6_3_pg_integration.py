"""
backend/tests/jobs/test_phase_6_3_pg_integration.py

Live PostgreSQL 16 Integration Tests for Phase 6 Step 6.3:
- Verifies Migration 0034 schema extensions on `study_materials` and minimal
  RLS-scoped grants for `eduintel_worker` (while dispatcher/reaper remain table-isolated).
- Exercises end-to-end PostgreSQL transactions across `eduintel_app`, `eduintel_dispatcher`,
  and `eduintel_worker` for:
  1. Async study material upload -> transactional outbox -> worker OCR/RAG ingestion -> COMPLETED.
  2. Password reset request -> encrypted AES-256-GCM envelope -> delivery -> DB payload scrub.
  3. Parent progress report enqueue -> dispatch -> worker execution -> masked result_summary.
"""

from __future__ import annotations

import os
import tempfile
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.auth.security import hash_password
from app.auth.service import request_password_reset
from app.institutions.models import Institution, InstitutionMembership
from app.jobs.dispatcher import OutboxDispatcher
from app.jobs.models import JobStatus
from app.jobs.service import enqueue_job
from app.jobs.worker import process_job_delivery, register_builtin_job_handlers
from app.teacher.service import save_study_material
from app.users.models import StudentProfile, TeacherProfile, User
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
async def _isolated_tenant_fixture():
    """Creates and cleans up an isolated institution + users across committed multi-role runs."""
    inst_id = uuid.uuid4()
    mig_url = os.getenv("MIGRATION_DATABASE_URL") or TEST_DATABASE_URL
    assert_safe_test_database(mig_url)
    mig_engine = create_async_engine(mig_url, future=True, poolclass=NullPool)
    mig_factory = async_sessionmaker(bind=mig_engine, class_=AsyncSession, expire_on_commit=False)

    async with mig_factory() as s:
        async with s.begin():
            s.add(
                Institution(
                    id=inst_id,
                    name=f"Phase63 Test Inst {inst_id.hex[:8]}",
                    slug=f"p63-test-{inst_id.hex[:8]}",
                    is_active=True,
                )
            )
    try:
        yield inst_id, mig_factory
    finally:
        async with mig_factory() as s:
            async with s.begin():
                await s.execute(text("DELETE FROM public.study_materials WHERE institution_id = :i"), {"i": inst_id})
                await s.execute(text("DELETE FROM public.job_attempts WHERE institution_id = :i"), {"i": inst_id})
                await s.execute(text("DELETE FROM public.job_outbox WHERE institution_id = :i"), {"i": inst_id})
                await s.execute(text("DELETE FROM public.background_jobs WHERE institution_id = :i"), {"i": inst_id})
                await s.execute(
                    text(
                        "DELETE FROM public.password_reset_tokens WHERE user_id IN "
                        "(SELECT user_id FROM public.institution_memberships WHERE institution_id = :i)"
                    ),
                    {"i": inst_id},
                )
                await s.execute(text("DELETE FROM public.student_profiles WHERE institution_id = :i"), {"i": inst_id})
                await s.execute(text("DELETE FROM public.teacher_profiles WHERE institution_id = :i"), {"i": inst_id})
                await s.execute(
                    text(
                        "DELETE FROM public.users WHERE id IN "
                        "(SELECT user_id FROM public.institution_memberships WHERE institution_id = :i)"
                    ),
                    {"i": inst_id},
                )
                await s.execute(text("DELETE FROM public.institution_memberships WHERE institution_id = :i"), {"i": inst_id})
                await s.execute(text("DELETE FROM public.institutions WHERE id = :i"), {"i": inst_id})
        await mig_engine.dispose()


class TestPhase63LivePgIntegration:
    async def test_migration_0034_columns_and_worker_privilege_boundaries(self, db_connection):
        cols = {
            r.column_name
            for r in (
                await db_connection.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = 'public' AND table_name = 'study_materials'"
                    )
                )
            ).fetchall()
        }
        assert {"ingestion_status", "ingestion_job_id", "ingestion_error", "ingested_at"}.issubset(cols)

        # Verify eduintel_worker holds required DML on Phase 6.3 targets
        priv_check = (
            await db_connection.execute(
                text(
                    """
                    SELECT
                        has_table_privilege('eduintel_worker', 'public.study_materials', 'SELECT, UPDATE') AS worker_materials,
                        has_table_privilege('eduintel_worker', 'public.student_profiles', 'SELECT') AS worker_students,
                        has_table_privilege('eduintel_worker', 'public.tenant_ai_quotas', 'SELECT, INSERT, UPDATE') AS worker_quotas,
                        NOT has_table_privilege('eduintel_worker', 'public.study_materials', 'DELETE') AS worker_no_delete_mat,
                        NOT has_table_privilege('eduintel_dispatcher', 'public.study_materials', 'SELECT') AS disp_no_mat,
                        NOT has_table_privilege('eduintel_reaper', 'public.study_materials', 'SELECT') AS reaper_no_mat
                    """
                )
            )
        ).fetchone()
        assert priv_check.worker_materials is True
        assert priv_check.worker_students is True
        assert priv_check.worker_quotas is True
        assert priv_check.worker_no_delete_mat is True
        assert priv_check.disp_no_mat is True
        assert priv_check.reaper_no_mat is True

    async def test_live_study_material_async_rag_pipeline_and_tenant_isolation(self):
        register_builtin_job_handlers()

        async with _isolated_tenant_fixture() as (inst_id, mig_factory):
            teacher_id = uuid.uuid4()
            async with mig_factory() as s:
                async with s.begin():
                    await s.execute(text("SELECT set_config('app.current_institution_id', :i, true)"), {"i": str(inst_id)})
                    s.add(
                        User(
                            id=teacher_id,
                            email=f"teacher-{teacher_id.hex[:6]}@p63.test",
                            name="Prof Newton",
                            hashed_password=hash_password("Pass123!"),
                            role="teacher",
                            is_active=True,
                        )
                    )
                    await s.flush()
                    s.add(InstitutionMembership(institution_id=inst_id, user_id=teacher_id, role="teacher", status="active"))
                    s.add(TeacherProfile(institution_id=inst_id, user_id=teacher_id, subjects="Physics"))

            async with (
                _role_session_factory("eduintel_app", "TEST_DATABASE_URL") as app_factory,
                _role_session_factory("eduintel_dispatcher", "DISPATCHER_DATABASE_URL") as disp_factory,
                _role_session_factory("eduintel_worker", "WORKER_DATABASE_URL") as worker_factory,
            ):
                with tempfile.TemporaryDirectory() as tmp_upload_dir:
                    mock_file = MagicMock()
                    mock_file.filename = "../../dir/optics.pdf"
                    mock_file.content_type = "application/pdf"
                    mock_file.read = AsyncMock(return_value=b"%PDF-1.4 Optics notes")

                    with patch("app.teacher.service.STUDY_MATERIAL_UPLOAD_DIR", tmp_upload_dir):
                        async with app_factory() as s:
                            await s.execute(
                                text("SELECT set_config('app.current_institution_id', :i, false)"),
                                {"i": str(inst_id)},
                            )
                            material = await save_study_material(
                                db=s,
                                institution_id=inst_id,
                                teacher_id=teacher_id,
                                subject="Physics",
                                title="Optics Notes",
                                description="Wave optics",
                                file=mock_file,
                            )
                            material_id = material.id
                            job_id = material.ingestion_job_id
                            assert material.ingestion_status == "QUEUED"
                            assert material.original_filename == "optics.pdf"
                            assert job_id is not None

                    redis_pool = MagicMock()
                    redis_pool.enqueue_job = AsyncMock(return_value=MagicMock())
                    disp = OutboxDispatcher(session_factory=disp_factory, redis_pool=redis_pool)
                    claimed_items = [c for c in await disp.claim_batch(uuid.uuid4()) if c.job_id == job_id]
                    assert len(claimed_items) == 1
                    published = await disp.publish_batch(claimed_items)
                    assert len(published) == 1

                    # Execute worker against real PostgreSQL 16 (eduintel_worker role)
                    with (
                        patch(
                            "app.rag.jobs.ocr_service.extract_text_from_pdf",
                            return_value={"extracted_text": "Huygens principle explains wavefronts."},
                        ),
                        patch(
                            "app.rag.jobs.ingest_study_material",
                            return_value={"ingested": True, "chunk_count": 1},
                        ) as mock_ingest,
                    ):
                        outcome = await process_job_delivery(
                            session_factory=worker_factory,
                            job_id=job_id,
                            dispatch_token=claimed_items[0].dispatch_token,
                            worker_id="p63-live-worker",
                        )
                        assert outcome == "completed"
                        mock_ingest.assert_called_once()

                # Verify final PostgreSQL state
                async with mig_factory() as s:
                    mat_row = (
                        await s.execute(
                            text("SELECT ingestion_status, extracted_text, extraction_method FROM public.study_materials WHERE id = :m"),
                            {"m": material_id},
                        )
                    ).fetchone()
                    job_row = (
                        await s.execute(
                            text("SELECT status, attempt_count FROM public.background_jobs WHERE id = :j"),
                            {"j": job_id},
                        )
                    ).fetchone()
                    assert mat_row.ingestion_status == "COMPLETED"
                    assert mat_row.extracted_text == "Huygens principle explains wavefronts."
                    assert mat_row.extraction_method == "pdf_text"
                    assert job_row.status == JobStatus.COMPLETED.value
                    assert job_row.attempt_count == 1

                # Verify cross-tenant RLS blocks foreign institution reads
                other_inst = uuid.uuid4()
                async with app_factory() as s:
                    async with s.begin():
                        await s.execute(
                            text("SELECT set_config('app.current_institution_id', :i, true)"),
                            {"i": str(other_inst)},
                        )
                        leaked = (
                            await s.execute(
                                text("SELECT id FROM public.study_materials WHERE id = :m"),
                                {"m": material_id},
                            )
                        ).fetchall()
                        assert leaked == []

    async def test_live_password_reset_encrypted_envelope_and_db_scrub(self):
        register_builtin_job_handlers()

        async with _isolated_tenant_fixture() as (inst_id, mig_factory):
            student_id = uuid.uuid4()
            email = f"reset-{student_id.hex[:8]}@p63.test"
            async with mig_factory() as s:
                async with s.begin():
                    await s.execute(text("SELECT set_config('app.current_institution_id', :i, true)"), {"i": str(inst_id)})
                    s.add(
                        User(
                            id=student_id,
                            email=email,
                            name="Reset Student",
                            hashed_password=hash_password("Pass123!"),
                            role="student",
                            is_active=True,
                        )
                    )
                    await s.flush()
                    s.add(InstitutionMembership(institution_id=inst_id, user_id=student_id, role="student", status="active"))

            async with (
                _role_session_factory("eduintel_app", "TEST_DATABASE_URL") as app_factory,
                _role_session_factory("eduintel_dispatcher", "DISPATCHER_DATABASE_URL") as disp_factory,
                _role_session_factory("eduintel_worker", "WORKER_DATABASE_URL") as worker_factory,
            ):
                async with app_factory() as s:
                    raw_token, recipient = await request_password_reset(s, email)
                    assert raw_token is not None
                    assert recipient == email

                # Assert raw_token & email NEVER appear in PostgreSQL outbox or job payloads
                async with mig_factory() as s:
                    job_row = (
                        await s.execute(
                            text(
                                "SELECT id, payload::text AS payload_text FROM public.background_jobs "
                                "WHERE institution_id = :i AND job_type = 'email.send_password_reset'"
                            ),
                            {"i": inst_id},
                        )
                    ).fetchone()
                    outbox_row = (
                        await s.execute(
                            text(
                                "SELECT payload::text AS payload_text FROM public.job_outbox "
                                "WHERE institution_id = :i AND job_id = :j"
                            ),
                            {"i": inst_id, "j": job_row.id},
                        )
                    ).fetchone()
                    assert raw_token not in job_row.payload_text
                    assert email not in job_row.payload_text
                    assert raw_token not in outbox_row.payload_text
                    job_id = job_row.id

                disp = OutboxDispatcher(session_factory=disp_factory, redis_pool=MagicMock())
                claimed = [c for c in await disp.claim_batch(uuid.uuid4()) if c.job_id == job_id]
                assert len(claimed) == 1

                with patch("app.jobs.email.send_email_async", new=AsyncMock(return_value={"status": "sent"})) as mock_send:
                    outcome = await process_job_delivery(
                        session_factory=worker_factory,
                        job_id=job_id,
                        dispatch_token=claimed[0].dispatch_token,
                        worker_id="p63-live-worker",
                    )
                    assert outcome == "completed"
                    mock_send.assert_awaited_once()
                    assert raw_token in mock_send.await_args.kwargs["body"]

                # Envelope must be scrubbed to [REDACTED] in PostgreSQL
                async with mig_factory() as s:
                    after_row = (
                        await s.execute(
                            text("SELECT status, payload FROM public.background_jobs WHERE id = :j"),
                            {"j": job_id},
                        )
                    ).fetchone()
                    assert after_row.status == JobStatus.COMPLETED.value
                    assert after_row.payload == {"envelope": "[REDACTED]"}

    async def test_live_parent_report_job_pipeline_masks_recipient(self):
        register_builtin_job_handlers()

        async with _isolated_tenant_fixture() as (inst_id, mig_factory):
            student_id = uuid.uuid4()
            parent_email = "guardian.live@p63.test"
            async with mig_factory() as s:
                async with s.begin():
                    await s.execute(text("SELECT set_config('app.current_institution_id', :i, true)"), {"i": str(inst_id)})
                    s.add(
                        User(
                            id=student_id,
                            email=f"stu-{student_id.hex[:6]}@p63.test",
                            name="Aarav Live",
                            hashed_password=hash_password("Pass123!"),
                            role="student",
                            is_active=True,
                        )
                    )
                    await s.flush()
                    s.add(InstitutionMembership(institution_id=inst_id, user_id=student_id, role="student", status="active"))
                    s.add(
                        StudentProfile(
                            institution_id=inst_id,
                            user_id=student_id,
                            grade="10",
                            section="A",
                            parent_email=parent_email,
                        )
                    )

            async with (
                _role_session_factory("eduintel_app", "TEST_DATABASE_URL") as app_factory,
                _role_session_factory("eduintel_dispatcher", "DISPATCHER_DATABASE_URL") as disp_factory,
                _role_session_factory("eduintel_worker", "WORKER_DATABASE_URL") as worker_factory,
            ):
                async with app_factory() as s:
                    async with s.begin():
                        await s.execute(text("SELECT set_config('app.current_institution_id', :i, true)"), {"i": str(inst_id)})
                        job = await enqueue_job(
                            s,
                            institution_id=inst_id,
                            job_type="reports.generate_and_send_parent_report",
                            payload={"student_id": str(student_id), "generated_by_user_id": None},
                        )
                        job_id = job.id

                disp = OutboxDispatcher(session_factory=disp_factory, redis_pool=MagicMock())
                claimed = [c for c in await disp.claim_batch(uuid.uuid4()) if c.job_id == job_id]
                assert len(claimed) == 1

                with patch(
                    "app.reports.jobs.generate_and_send_report",
                    new=AsyncMock(return_value={"status": "sent", "report_body": "Private report", "redaction_count": 2}),
                ):
                    outcome = await process_job_delivery(
                        session_factory=worker_factory,
                        job_id=job_id,
                        dispatch_token=claimed[0].dispatch_token,
                        worker_id="p63-live-worker",
                    )
                    assert outcome == "completed"

                async with mig_factory() as s:
                    row = (
                        await s.execute(
                            text("SELECT status, result_summary FROM public.background_jobs WHERE id = :j"),
                            {"j": job_id},
                        )
                    ).fetchone()
                    assert row.status == JobStatus.COMPLETED.value
                    assert row.result_summary["recipient"] == "g***@p63.test"
                    assert "Private report" not in str(row.result_summary)
