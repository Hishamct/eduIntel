"""
backend/app/jobs/email.py

Durable SMTP Email Dispatch Helpers & Worker Handlers (Phase 6 Step 6.3).
Provides non-blocking SMTP transport (`asyncio.to_thread`), transient vs
permanent error classification, PII masking, and automatic payload redaction.
"""

from __future__ import annotations

import asyncio
import logging
import smtplib
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import text

from app.core.config import settings
from app.core.resilience import (
    CircuitBreakerOpenError,
    ProviderErrorCategory,
    get_circuit_breaker,
)
from app.jobs.crypto import decrypt_token_envelope
from app.jobs.db import daemon_tenant_session_scope
from app.jobs.registry import JobExecutionContext, NonRetryableJobError, job_registry
from app.reports.parent_report_agent import send_email_direct

logger = logging.getLogger("app.jobs.email")

PASSWORD_RESET_ENVELOPE_TTL_SECONDS = 1800
ADMIN_INVITE_ENVELOPE_TTL_SECONDS = 48 * 3600

_REDACTED_PAYLOAD_JSON = '{"envelope": "[REDACTED]"}'


class EmailDeliveryTransientError(Exception):
    """Raised on transient SMTP/network errors that should trigger worker backoff retry."""


def mask_email(email: str | None) -> str:
    """Redacts email local-part so PII never enters job error tables or logs."""
    if not email or "@" not in email:
        return "***"
    local, domain = email.split("@", 1)
    prefix = local[:1] if local else "*"
    return f"{prefix}***@{domain}"


def _is_smtp_configured() -> bool:
    host = getattr(settings, "SMTP_HOST", None)
    return bool(host and host.strip().lower() not in ("", "none", "disabled"))


_PERMANENT_SMTP_MARKERS = (
    "550 ",
    "551 ",
    "552 ",
    "553 ",
    "554 ",
    "recipientsrefused",
    "recipient refused",
    "invalid address",
    "authentication failed",
)


def is_permanent_smtp_error_text(detail: str) -> bool:
    """Returns True if an SMTP error detail represents a non-retryable terminal failure."""
    lowered = (detail or "").lower()
    return any(marker in lowered for marker in _PERMANENT_SMTP_MARKERS)


def _classify_smtp_failure(detail: str, masked_recipient: str) -> Exception:
    if is_permanent_smtp_error_text(detail):
        return NonRetryableJobError(f"Permanent SMTP failure delivering to {masked_recipient}")
    return EmailDeliveryTransientError(f"Transient SMTP failure delivering to {masked_recipient}")


async def send_email_async(*, to_email: str, subject: str, body: str) -> dict[str, Any]:
    """
    Non-blocking SMTP dispatch wrapper guarded by the `smtp_delivery` circuit breaker.
    Isolates bad recipient rejections (5xx) so they never trip relay health circuits.
    """
    if not _is_smtp_configured():
        raise NonRetryableJobError("SMTP host is unconfigured or disabled")

    masked = mask_email(to_email)
    smtp_breaker = get_circuit_breaker("smtp_delivery")

    try:
        is_probe = await smtp_breaker.before_call_async()
    except CircuitBreakerOpenError as exc:
        raise EmailDeliveryTransientError(
            f"SMTP circuit open for {masked} (retry in ~{exc.retry_after_seconds}s)"
        ) from exc

    probe_settled = False
    try:
        try:
            result = await asyncio.to_thread(
                send_email_direct,
                to_email=to_email,
                subject=subject,
                body=body,
            )
        except smtplib.SMTPRecipientsRefused as exc:
            smtp_breaker.release_probe_slot(is_probe)
            probe_settled = True
            raise NonRetryableJobError(f"Permanent SMTP recipient refusal for {masked}") from exc
        except smtplib.SMTPAuthenticationError as exc:
            smtp_breaker.release_probe_slot(is_probe)
            probe_settled = True
            raise NonRetryableJobError(f"Permanent SMTP authentication failure for {masked}") from exc
        except Exception as exc:
            err = EmailDeliveryTransientError(f"Transient SMTP error ({type(exc).__name__}) for {masked}")
            await smtp_breaker.record_failure_async(ProviderErrorCategory.TRANSIENT, err, is_probe=is_probe)
            probe_settled = True
            raise err from exc

        if result.get("status") == "sent":
            await smtp_breaker.record_success_async(is_probe=is_probe)
            probe_settled = True
            return result

        detail = str(result.get("detail", "SMTP error"))
        classified = _classify_smtp_failure(detail, masked)
        if isinstance(classified, NonRetryableJobError):
            smtp_breaker.release_probe_slot(is_probe)
            probe_settled = True
            raise classified

        await smtp_breaker.record_failure_async(ProviderErrorCategory.TRANSIENT, classified, is_probe=is_probe)
        probe_settled = True
        raise classified
    finally:
        if not probe_settled:
            smtp_breaker.release_probe_slot(is_probe)


@asynccontextmanager
async def _scoped_session(ctx: JobExecutionContext):
    if ctx.session_factory is not None:
        async with daemon_tenant_session_scope(ctx.session_factory, ctx.institution_id) as session:
            yield session
    else:
        yield ctx.db


async def _scrub_sensitive_job_payload(ctx: JobExecutionContext) -> None:
    """Overwrites encrypted token envelopes once delivery finishes or expires."""
    try:
        async with _scoped_session(ctx) as session:
            await session.execute(
                text(
                    "UPDATE public.background_jobs SET payload = CAST(:redacted AS jsonb) "
                    "WHERE id = :job_id AND institution_id = :inst_id"
                ),
                {
                    "redacted": _REDACTED_PAYLOAD_JSON,
                    "job_id": ctx.job_id,
                    "inst_id": ctx.institution_id,
                },
            )
            await session.execute(
                text(
                    "UPDATE public.job_outbox SET payload = CAST(:redacted AS jsonb) "
                    "WHERE job_id = :job_id AND institution_id = :inst_id"
                ),
                {
                    "redacted": _REDACTED_PAYLOAD_JSON,
                    "job_id": ctx.job_id,
                    "inst_id": ctx.institution_id,
                },
            )
    except Exception as exc:
        logger.warning("Failed to scrub sensitive payload for job_id=%s: %s", ctx.job_id, type(exc).__name__)


async def handle_send_password_reset_email(ctx: JobExecutionContext) -> dict[str, Any]:
    """Decrypts password-reset envelope in memory, dispatches SMTP, and scrubs payload."""
    envelope = ctx.payload.get("envelope")
    scrub_needed = False
    try:
        data = decrypt_token_envelope(
            str(envelope or ""),
            max_age_seconds=PASSWORD_RESET_ENVELOPE_TTL_SECONDS,
        )
        raw_token = str(data.get("token") or "")
        recipient_email = str(data.get("recipient") or "")
        if not raw_token or not recipient_email:
            scrub_needed = True
            raise NonRetryableJobError("Password reset envelope missing required fields")

        reset_url = f"{settings.FRONTEND_BASE_URL}/reset-password?token={raw_token}"
        body = (
            "You requested a password reset for your EduIntel account.\n\n"
            f"Click the link below to set a new password:\n{reset_url}\n\n"
            "This link expires in 30 minutes. If you did not make this request, you can safely ignore this email."
        )
        await send_email_async(
            to_email=recipient_email,
            subject="EduIntel — Password Reset Request",
            body=body,
        )
        scrub_needed = True
        return {"status": "sent", "recipient": mask_email(recipient_email)}
    except NonRetryableJobError:
        scrub_needed = True
        raise
    finally:
        if scrub_needed:
            await _scrub_sensitive_job_payload(ctx)


async def handle_send_admin_invitation_email(ctx: JobExecutionContext) -> dict[str, Any]:
    """Retries institution admin activation email delivery using encrypted envelope."""
    envelope = ctx.payload.get("envelope")
    scrub_needed = False
    try:
        data = decrypt_token_envelope(
            str(envelope or ""),
            max_age_seconds=ADMIN_INVITE_ENVELOPE_TTL_SECONDS,
        )
        raw_token = str(data.get("token") or "")
        recipient_email = str(data.get("recipient") or "")
        recipient_name = str(data.get("recipient_name") or "Administrator")
        institution_name = str(data.get("institution_name") or "EduIntel Institution")
        if not raw_token or not recipient_email:
            scrub_needed = True
            raise NonRetryableJobError("Admin invitation envelope missing required fields")

        activation_url = f"{settings.FRONTEND_BASE_URL}/reset-password?token={raw_token}"
        body = (
            f"Hello {recipient_name},\n\n"
            f"You have been designated as the initial administrator for {institution_name} on EduIntel AI.\n\n"
            f"Please click the link below to activate your account and choose your password:\n"
            f"{activation_url}\n\n"
            f"This invitation link expires in 48 hours and can only be used once.\n"
            f"If you were not expecting this invitation, please contact your platform administrator."
        )
        await send_email_async(
            to_email=recipient_email,
            subject=f"EduIntel — Invitation to Administer {institution_name}",
            body=body,
        )
        scrub_needed = True
        return {"status": "sent", "recipient": mask_email(recipient_email)}
    except NonRetryableJobError:
        scrub_needed = True
        raise
    finally:
        if scrub_needed:
            await _scrub_sensitive_job_payload(ctx)


job_registry.register(
    "email.send_password_reset",
    handle_send_password_reset_email,
    max_attempts=3,
    timeout_seconds=30,
    backoff_base_seconds=5,
)
job_registry.register(
    "email.send_admin_invitation",
    handle_send_admin_invitation_email,
    max_attempts=3,
    timeout_seconds=30,
    backoff_base_seconds=10,
)
