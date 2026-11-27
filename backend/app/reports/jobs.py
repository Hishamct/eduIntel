"""
backend/app/reports/jobs.py

Asynchronous Parent Progress Report Generation & SMTP Delivery Job Handler
(Phase 6 Step 6.3).
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlalchemy import select

from app.core.config import settings
from app.core.json_encoder import ParentReportPayloadTooLargeError
from app.core.resilience import ProviderPermanentError
from app.jobs.email import is_permanent_smtp_error_text, mask_email
from app.jobs.registry import JobExecutionContext, NonRetryableJobError, job_registry
from app.observability.quota import (
    MeteredRequestContext,
    get_current_metered_context,
    metered_execution_context,
)
from app.reports.parent_report_agent import (
    ParentReportDeliveryError,
    ParentReportGenerationError,
    ParentReportGuardrailError,
    generate_and_send_report,
)
from app.users.models import StudentProfile, User

logger = logging.getLogger("app.reports.jobs")


async def handle_generate_and_send_parent_report(ctx: JobExecutionContext) -> dict[str, Any]:
    """
    Resolves student & verified parent_email from PostgreSQL inside tenant RLS scope,
    generates an AI parent report under MeteredRequestContext, and delivers via SMTP.
    """
    raw_student_id = ctx.payload.get("student_id")
    raw_actor_id = ctx.payload.get("generated_by_user_id")
    custom_message_note = ctx.payload.get("custom_message_note")

    if not raw_student_id:
        raise NonRetryableJobError("Missing student_id in parent report payload")

    try:
        student_uuid = uuid.UUID(str(raw_student_id))
        actor_uuid = uuid.UUID(str(raw_actor_id)) if raw_actor_id else None
    except ValueError as exc:
        raise NonRetryableJobError("Invalid UUID in parent report job payload") from exc

    row = (
        await ctx.db.execute(
            select(User, StudentProfile)
            .join(StudentProfile, StudentProfile.user_id == User.id)
            .where(
                User.id == student_uuid,
                StudentProfile.institution_id == ctx.institution_id,
            )
        )
    ).first()
    if not row:
        raise NonRetryableJobError(f"Student {student_uuid} not found in tenant scope")

    student_user, profile = row
    if not profile.parent_email:
        raise NonRetryableJobError("Student has no registered parent email on file")

    metered_ctx = None
    if settings.ENABLE_TENANT_AI_QUOTAS or get_current_metered_context() is not None:
        metered_user_id = actor_uuid or student_uuid
        metered_ctx = MeteredRequestContext(
            institution_id=ctx.institution_id,
            user_id=metered_user_id,
            endpoint="reports/parent-report",
            usage_category="interactive_ai",
            idempotency_key=f"parent_report:{ctx.job_id}",
        )

    async def _run() -> dict[str, Any]:
        return await generate_and_send_report(
            student_id=str(student_uuid),
            student_name=student_user.name or "Student",
            parent_email=profile.parent_email,
            db=ctx.db,
            generated_by_user_id=actor_uuid,
            institution_id=ctx.institution_id,
            custom_message_note=custom_message_note,
        )

    try:
        if metered_ctx is not None:
            with metered_execution_context(metered_ctx):
                report_result = await _run()
        else:
            report_result = await _run()
    except (ValueError, ParentReportGuardrailError, ParentReportPayloadTooLargeError) as exc:
        raise NonRetryableJobError(str(exc)) from exc
    except ParentReportGenerationError as exc:
        if isinstance(exc.__cause__, ProviderPermanentError):
            raise NonRetryableJobError(str(exc)) from exc
        raise
    except ParentReportDeliveryError as exc:
        if is_permanent_smtp_error_text(str(exc)):
            raise NonRetryableJobError(str(exc)) from exc
        raise

    return {
        "status": report_result.get("status", "sent"),
        "student_id": str(student_uuid),
        "recipient": mask_email(profile.parent_email),
        "redaction_count": report_result.get("redaction_count", 0),
    }


job_registry.register(
    "reports.generate_and_send_parent_report",
    handle_generate_and_send_parent_report,
    max_attempts=3,
    timeout_seconds=120,
    backoff_base_seconds=10,
)
