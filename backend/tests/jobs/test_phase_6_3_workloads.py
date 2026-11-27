"""
backend/tests/jobs/test_phase_6_3_workloads.py

Hermetic unit & workflow tests for Phase 6 Step 6.3:
- Async study material OCR/PDF extraction and tenant-scoped RAG ingestion (`rag.ingest_study_material`).
- Encrypted password-reset & admin-invitation token envelopes (AES-256-GCM + payload redaction).
- Non-blocking SMTP transport classification (transient retry vs permanent NonRetryableJobError).
- Asynchronous parent progress reports (`202 Accepted` + `reports.generate_and_send_parent_report`).
- Worker startup handler registration.
"""

from __future__ import annotations

import smtplib
import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.auth.service import request_password_reset
from app.core.config import settings
from app.core.database import get_db
from app.core.tenant import get_tenant_db
from app.jobs.crypto import decrypt_token_envelope, encrypt_token_envelope
from app.jobs.email import (
    EmailDeliveryTransientError,
    handle_send_admin_invitation_email,
    handle_send_password_reset_email,
    mask_email,
    send_email_async,
)
from app.jobs.registry import JobExecutionContext, NonRetryableJobError, job_registry
from app.jobs.worker import register_builtin_job_handlers
from app.main import app
from app.rag.jobs import handle_rag_ingest_study_material
from app.reports.jobs import handle_generate_and_send_parent_report
from app.reports.parent_report_agent import ParentReportDeliveryError, ParentReportGuardrailError
from app.users.dependencies import get_current_user


@pytest.fixture(scope="session", autouse=True)
def verify_and_prepare_test_database():
    """Overrides DB session setup for offline Phase 6.3 unit tests."""
    pass


def _make_ctx(job_type: str, payload: dict, *, db=None, inst_id=None) -> JobExecutionContext:
    return JobExecutionContext(
        job_id=uuid.uuid4(),
        institution_id=inst_id or uuid.uuid4(),
        job_type=job_type,
        payload=payload,
        attempt_number=1,
        attempt_id=uuid.uuid4(),
        worker_id="worker-6-3-test",
        db=db or AsyncMock(),
    )


class TestPhase63WorkerRegistration:
    def test_builtin_handlers_registered(self):
        register_builtin_job_handlers()
        registered = set(job_registry.registered_types())
        assert {
            "system.noop",
            "rag.ingest_study_material",
            "email.send_password_reset",
            "email.send_admin_invitation",
            "reports.generate_and_send_parent_report",
        }.issubset(registered)


class TestPhase63CryptoAndEmail:
    def test_token_envelope_roundtrip_and_tamper_expiry_checks(self):
        env = encrypt_token_envelope({"token": "secret-tok-123", "recipient": "user@school.edu"})
        assert "secret-tok-123" not in env
        assert "user@school.edu" not in env

        decoded = decrypt_token_envelope(env, max_age_seconds=1800)
        assert decoded["token"] == "secret-tok-123"
        assert decoded["recipient"] == "user@school.edu"

        # Tampered envelope fails closed
        with pytest.raises(NonRetryableJobError):
            decrypt_token_envelope(env[:-4] + "AAAA", max_age_seconds=1800)

        # Redacted placeholder fails closed
        with pytest.raises(NonRetryableJobError):
            decrypt_token_envelope("[REDACTED]", max_age_seconds=1800)

        # Expired envelope fails closed
        expired_env = encrypt_token_envelope(
            {"token": "old-tok", "recipient": "u@s.edu", "issued_at": int(time.time()) - 3600}
        )
        with pytest.raises(NonRetryableJobError, match="expired"):
            decrypt_token_envelope(expired_env, max_age_seconds=1800)

    def test_mask_email_hides_local_part(self):
        assert mask_email("alice.smith@eduintel.ai") == "a***@eduintel.ai"
        assert mask_email("bad-email") == "***"

    async def test_send_email_async_error_classification(self):
        with patch.object(settings, "SMTP_HOST", "none"):
            with pytest.raises(NonRetryableJobError, match="unconfigured"):
                await send_email_async(to_email="a@b.com", subject="Hi", body="Body")

        with (
            patch.object(settings, "SMTP_HOST", "smtp.test.local"),
            patch("app.jobs.email.send_email_direct", return_value={"status": "error", "detail": "550 User unknown"}),
        ):
            with pytest.raises(NonRetryableJobError, match="Permanent SMTP"):
                await send_email_async(to_email="alice@test.local", subject="Hi", body="Body")

        with (
            patch.object(settings, "SMTP_HOST", "smtp.test.local"),
            patch("app.jobs.email.send_email_direct", side_effect=smtplib.SMTPRecipientsRefused({})),
        ):
            with pytest.raises(NonRetryableJobError):
                await send_email_async(to_email="alice@test.local", subject="Hi", body="Body")

        with (
            patch.object(settings, "SMTP_HOST", "smtp.test.local"),
            patch("app.jobs.email.send_email_direct", return_value={"status": "error", "detail": "421 Try again later"}),
        ):
            with pytest.raises(EmailDeliveryTransientError, match="Transient SMTP"):
                await send_email_async(to_email="alice@test.local", subject="Hi", body="Body")

    async def test_request_password_reset_never_stores_plaintext_token_in_job_payload(self):
        mock_db = AsyncMock()
        mock_db.add = MagicMock()
        user_id = uuid.uuid4()
        inst_id = uuid.uuid4()
        user_obj = SimpleNamespace(
            id=user_id,
            email="student@eduintel.ai",
            is_active=True,
            institution_id=inst_id,
        )

        with (
            patch("app.auth.service.get_user_by_email", new=AsyncMock(return_value=user_obj)),
            patch("app.auth.service.enqueue_job", new=AsyncMock()) as mock_enqueue,
        ):
            raw_token, recipient = await request_password_reset(mock_db, "student@eduintel.ai")

        assert raw_token is not None
        assert recipient == "student@eduintel.ai"
        mock_enqueue.assert_awaited_once()
        kwargs = mock_enqueue.await_args.kwargs
        assert kwargs["job_type"] == "email.send_password_reset"
        assert kwargs["institution_id"] == inst_id
        payload_str = str(kwargs["payload"])
        assert raw_token not in payload_str
        assert "student@eduintel.ai" not in payload_str

    async def test_password_reset_handler_delivers_and_scrubs_payload(self):
        envelope = encrypt_token_envelope({"token": "reset-raw-999", "recipient": "bob@eduintel.ai"})
        mock_db = AsyncMock()
        ctx = _make_ctx("email.send_password_reset", {"envelope": envelope}, db=mock_db)

        with patch("app.jobs.email.send_email_async", new=AsyncMock(return_value={"status": "sent"})) as mock_send:
            res = await handle_send_password_reset_email(ctx)

        assert res == {"status": "sent", "recipient": "b***@eduintel.ai"}
        mock_send.assert_awaited_once()
        assert "reset-raw-999" in mock_send.await_args.kwargs["body"]
        # Both background_jobs and job_outbox payload scrub UPDATEs executed
        assert mock_db.execute.await_count == 2

    async def test_admin_invitation_handler_delivers_and_scrubs_payload(self):
        envelope = encrypt_token_envelope(
            {
                "token": "invite-tok-777",
                "recipient": "principal@eduintel.ai",
                "recipient_name": "Principal Lee",
                "institution_name": "Apex Academy",
            }
        )
        mock_db = AsyncMock()
        ctx = _make_ctx("email.send_admin_invitation", {"envelope": envelope}, db=mock_db)

        with patch("app.jobs.email.send_email_async", new=AsyncMock(return_value={"status": "sent"})) as mock_send:
            res = await handle_send_admin_invitation_email(ctx)

        assert res["status"] == "sent"
        assert "invite-tok-777" in mock_send.await_args.kwargs["body"]
        assert "Apex Academy" in mock_send.await_args.kwargs["subject"]
        assert mock_db.execute.await_count == 2


class TestPhase63AsyncRagIngestion:
    async def test_rag_ingest_handler_extracts_embeds_and_marks_completed(self, tmp_path):
        pdf_file = tmp_path / "physics.pdf"
        pdf_file.write_bytes(b"%PDF-1.4 fake bytes")

        inst_id = uuid.uuid4()
        mat_id = uuid.uuid4()
        teacher_id = uuid.uuid4()
        material = SimpleNamespace(
            id=mat_id,
            institution_id=inst_id,
            teacher_id=teacher_id,
            subject="Physics",
            title="Optics",
            file_path=str(pdf_file),
            extracted_text=None,
            extraction_method=None,
            ingestion_status="QUEUED",
            ingestion_error=None,
            ingested_at=None,
        )

        # 3 DB queries across phases 1 & 3 (Phase 1 load, Phase 3 verify)
        res1 = MagicMock()
        res1.scalar_one_or_none.return_value = material
        res2 = MagicMock()
        res2.scalar_one_or_none.return_value = material

        mock_db = AsyncMock()
        mock_db.execute = AsyncMock(side_effect=[res1, res2])
        ctx = _make_ctx(
            "rag.ingest_study_material",
            {"material_id": str(mat_id), "content_type": "application/pdf"},
            db=mock_db,
            inst_id=inst_id,
        )

        with (
            patch(
                "app.rag.jobs.ocr_service.extract_text_from_pdf",
                return_value={"extracted_text": "Snell's law describes refraction."},
            ),
            patch(
                "app.rag.jobs.ingest_study_material",
                return_value={"ingested": True, "chunk_count": 1},
            ) as mock_ingest,
        ):
            outcome = await handle_rag_ingest_study_material(ctx)

        assert outcome["ingested"] is True
        assert material.ingestion_status == "COMPLETED"
        assert material.extraction_method == "pdf_text"
        assert material.extracted_text == "Snell's law describes refraction."
        mock_ingest.assert_called_once_with(
            material_id=str(mat_id),
            subject="Physics",
            title="Optics",
            extracted_text="Snell's law describes refraction.",
            institution_id=str(inst_id),
        )

    async def test_rag_ingest_handler_cleans_up_if_deleted_mid_flight(self, tmp_path):
        pdf_file = tmp_path / "notes.pdf"
        pdf_file.write_bytes(b"%PDF-1.4")

        inst_id = uuid.uuid4()
        mat_id = uuid.uuid4()
        material = SimpleNamespace(
            id=mat_id,
            institution_id=inst_id,
            teacher_id=uuid.uuid4(),
            subject="Math",
            title="Algebra",
            file_path=str(pdf_file),
            extracted_text="Pre-extracted text",
            extraction_method="pdf_text",
            ingestion_status="QUEUED",
            ingestion_error=None,
            ingested_at=None,
        )

        res1 = MagicMock()
        res1.scalar_one_or_none.return_value = material
        res2 = MagicMock()
        res2.scalar_one_or_none.return_value = None  # Deleted while embedding ran

        mock_db = AsyncMock()
        mock_db.execute = AsyncMock(side_effect=[res1, res2])
        ctx = _make_ctx(
            "rag.ingest_study_material",
            {"material_id": str(mat_id), "content_type": "application/pdf"},
            db=mock_db,
            inst_id=inst_id,
        )

        with (
            patch("app.rag.jobs.ingest_study_material", return_value={"ingested": True, "chunk_count": 1}),
            patch("app.rag.jobs._cleanup_material_vectors") as mock_cleanup,
        ):
            outcome = await handle_rag_ingest_study_material(ctx)

        assert outcome["skipped"] is True
        assert outcome["reason"] == "material_deleted_mid_flight"
        mock_cleanup.assert_called_once_with(str(mat_id), str(inst_id))

    async def test_rag_ingest_handler_marks_failed_on_missing_file(self):
        inst_id = uuid.uuid4()
        mat_id = uuid.uuid4()
        material = SimpleNamespace(
            id=mat_id,
            institution_id=inst_id,
            teacher_id=uuid.uuid4(),
            subject="Chem",
            title="Missing",
            file_path="/tmp/nonexistent-phase63-file.pdf",  # nosec B108
            extracted_text=None,
            extraction_method=None,
            ingestion_status="QUEUED",
            ingestion_error=None,
        )
        res1 = MagicMock()
        res1.scalar_one_or_none.return_value = material
        res2 = MagicMock()
        res2.scalar_one_or_none.return_value = material

        mock_db = AsyncMock()
        mock_db.execute = AsyncMock(side_effect=[res1, res2])
        ctx = _make_ctx(
            "rag.ingest_study_material",
            {"material_id": str(mat_id), "content_type": "application/pdf"},
            db=mock_db,
            inst_id=inst_id,
        )

        with pytest.raises(NonRetryableJobError, match="missing on disk"):
            await handle_rag_ingest_study_material(ctx)
        assert material.ingestion_status == "FAILED"


class TestPhase63AsyncParentReports:
    async def test_post_parent_report_returns_202_and_enqueues_job(self):
        inst_id = uuid.uuid4()
        admin_id = uuid.uuid4()
        student_id = uuid.uuid4()
        job_id = uuid.uuid4()

        admin_user = SimpleNamespace(
            id=admin_id,
            role="admin",
            is_platform_admin=False,
            institution_id=inst_id,
        )
        student_user = SimpleNamespace(id=student_id, role="student", name="Aarav")
        profile = SimpleNamespace(grade="10", section="A", parent_email="parent@eduintel.ai")

        mock_db = AsyncMock()
        res = MagicMock()
        res.first.return_value = (student_user, profile)
        mock_db.execute = AsyncMock(return_value=res)

        app.dependency_overrides[get_current_user] = lambda: admin_user
        app.dependency_overrides[get_tenant_db] = lambda: mock_db
        app.dependency_overrides[get_db] = lambda: mock_db

        fake_job = SimpleNamespace(id=job_id)
        try:
            with patch("app.reports.router.enqueue_job", new=AsyncMock(return_value=fake_job)) as mock_enqueue:
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as client:
                    resp = await client.post(
                        f"/reports/parent-report/{student_id}",
                        json={"custom_message_note": "Great progress"},
                        headers={"Idempotency-Key": "idem-report-1"},
                    )

            assert resp.status_code == 202
            body = resp.json()
            assert body["job_id"] == str(job_id)
            assert body["status"] == "QUEUED"
            mock_enqueue.assert_awaited_once()
            assert mock_enqueue.await_args.kwargs["job_type"] == "reports.generate_and_send_parent_report"
            assert mock_enqueue.await_args.kwargs["idempotency_key"] == "idem-report-1"
        finally:
            app.dependency_overrides.clear()

    async def test_parent_report_handler_masks_email_and_classifies_errors(self):
        inst_id = uuid.uuid4()
        student_id = uuid.uuid4()
        actor_id = uuid.uuid4()
        student_user = SimpleNamespace(id=student_id, name="Aarav")
        profile = SimpleNamespace(parent_email="guardian@school.edu")

        res = MagicMock()
        res.first.return_value = (student_user, profile)
        mock_db = AsyncMock()
        mock_db.execute = AsyncMock(return_value=res)

        ctx = _make_ctx(
            "reports.generate_and_send_parent_report",
            {"student_id": str(student_id), "generated_by_user_id": str(actor_id)},
            db=mock_db,
            inst_id=inst_id,
        )

        with patch(
            "app.reports.jobs.generate_and_send_report",
            new=AsyncMock(return_value={"status": "sent", "report_body": "Sensitive prose", "redaction_count": 1}),
        ):
            outcome = await handle_generate_and_send_parent_report(ctx)

        assert outcome == {
            "status": "sent",
            "student_id": str(student_id),
            "recipient": "g***@school.edu",
            "redaction_count": 1,
        }
        assert "Sensitive prose" not in str(outcome)

        # Guardrail violation maps to NonRetryableJobError
        with patch(
            "app.reports.jobs.generate_and_send_report",
            new=AsyncMock(side_effect=ParentReportGuardrailError("unsafe output")),
        ):
            with pytest.raises(NonRetryableJobError):
                await handle_generate_and_send_parent_report(ctx)

        # Transient delivery failure stays retryable
        with patch(
            "app.reports.jobs.generate_and_send_report",
            new=AsyncMock(side_effect=ParentReportDeliveryError("SMTP timeout")),
        ):
            with pytest.raises(ParentReportDeliveryError):
                await handle_generate_and_send_parent_report(ctx)
