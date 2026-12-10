"""
backend/tests/core/test_external_service_resilience.py

Comprehensive Verification Suite for Phase 6 Step 6.5 (External Service Resilience):
1. Standardized error taxonomy (QUOTA_EXHAUSTED, TRANSIENT, PERMANENT).
2. ExternalCircuitBreaker lifecycle (CLOSED -> OPEN -> HALF_OPEN -> CLOSED), 4xx immunity,
   half-open probe concurrency bound, ThreadPoolExecutor safety, and Redis fail-soft sync.
3. Jittered exponential backoff helper + GroqProvider timeouts & transient retries.
4. LLMProviderRegistry failover & MeteredAIService zero-UNKNOWN_USAGE invariant when OPEN.
5. GeminiEmbeddingFunction resilience, RAG worker retry status preservation, SMTP relay
   circuit isolation (550 never trips breaker), and Parent Report permanent vs transient errors.
"""

from __future__ import annotations

import concurrent.futures
import smtplib
import time
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.config import settings
from app.core.llm_provider import (
    CircuitBreakerOpenError,
    GeminiProvider,
    GroqProvider,
    LLMProviderRegistry,
    ProviderPermanentError,
    ProviderTransientError,
)
from app.core.redis import RedisUnavailableError
from app.core.resilience import (
    CircuitState,
    ExternalCircuitBreaker,
    ProviderErrorCategory,
    classify_external_error,
    compute_backoff_delay,
    get_circuit_breaker,
)
from app.jobs.email import EmailDeliveryTransientError, send_email_async
from app.jobs.registry import JobExecutionContext, NonRetryableJobError
from app.observability.quota.context import MeteredRequestContext
from app.observability.quota.service import MeteredAIService
from app.rag.client import embed_contents_with_resilience
from app.rag.jobs import handle_rag_ingest_study_material
from app.reports.jobs import handle_generate_and_send_parent_report
from app.reports.parent_report_agent import (
    ParentReportDeliveryError,
    ParentReportGenerationError,
    send_email_direct,
)


@pytest.fixture(autouse=True, scope="module")
def verify_and_prepare_test_database():
    """Module-level override so unit resilience tests can run offline without PG."""
    yield


# ==============================================================================
# 1. Error Classification & Jittered Backoff
# ==============================================================================


class TestErrorClassificationAndBackoff:
    def test_error_classification_matrix(self):
        class _HttpErr(Exception):
            def __init__(self, status_code: int, msg: str = "") -> None:
                self.status_code = status_code
                super().__init__(msg or f"HTTP {status_code}")

        assert classify_external_error(_HttpErr(429, "Rate limit exceeded")) == ProviderErrorCategory.QUOTA_EXHAUSTED
        assert classify_external_error(RuntimeError("RESOURCE_EXHAUSTED")) == ProviderErrorCategory.QUOTA_EXHAUSTED

        assert classify_external_error(_HttpErr(502, "Bad gateway")) == ProviderErrorCategory.TRANSIENT
        assert classify_external_error(_HttpErr(503, "Unavailable")) == ProviderErrorCategory.TRANSIENT
        assert classify_external_error(_HttpErr(504, "Gateway Timeout")) == ProviderErrorCategory.TRANSIENT
        assert classify_external_error(TimeoutError("socket timed out")) == ProviderErrorCategory.TRANSIENT
        assert classify_external_error(ConnectionResetError("peer reset")) == ProviderErrorCategory.TRANSIENT

        assert classify_external_error(_HttpErr(400, "Invalid prompt schema")) == ProviderErrorCategory.PERMANENT
        assert classify_external_error(_HttpErr(401, "Unauthorized")) == ProviderErrorCategory.PERMANENT
        assert classify_external_error(_HttpErr(403, "Forbidden")) == ProviderErrorCategory.PERMANENT
        assert classify_external_error(ValueError("InvalidArgument: bad input")) == ProviderErrorCategory.PERMANENT

    def test_backoff_delay_bounds_with_and_without_jitter(self):
        deterministic = compute_backoff_delay(2, backoff_factor=2.0, max_delay_seconds=10.0, jitter_enabled=False)
        assert deterministic == 4.0

        capped = compute_backoff_delay(5, backoff_factor=2.0, max_delay_seconds=6.0, jitter_enabled=False)
        assert capped == 6.0

        samples = [
            compute_backoff_delay(1, backoff_factor=2.0, max_delay_seconds=10.0, jitter_enabled=True)
            for _ in range(25)
        ]
        assert all(1.0 <= s <= 2.0 for s in samples)
        assert len(set(samples)) > 1


# ==============================================================================
# 2. Circuit Breaker State Machine, Thread Safety & Redis Fail-Soft Sync
# ==============================================================================


class TestExternalCircuitBreaker:
    def test_state_transitions_and_4xx_immunity(self):
        breaker = ExternalCircuitBreaker(
            "test_breaker",
            failure_threshold=3,
            recovery_timeout_seconds=1,
            half_open_max_calls=1,
            success_threshold=2,
            redis_sync=False,
        )
        assert breaker.state == CircuitState.CLOSED

        # Permanent 4xx failures MUST NOT trip the breaker
        for _ in range(10):
            breaker.record_failure(ProviderErrorCategory.PERMANENT, ValueError("400 Bad Request"))
        assert breaker.state == CircuitState.CLOSED
        assert breaker.snapshot()["failure_count"] == 0

        # 3 transient failures trip CLOSED -> OPEN
        for _ in range(3):
            breaker.record_failure(ProviderErrorCategory.TRANSIENT, TimeoutError("504"))
        assert breaker.state == CircuitState.OPEN
        assert breaker.snapshot()["trips_total"] == 1

        # Immediate short-circuit while OPEN
        with pytest.raises(CircuitBreakerOpenError) as exc_info:
            breaker.before_call()
        assert exc_info.value.provider_name == "test_breaker"
        assert breaker.snapshot()["short_circuits_total"] == 1

        # Advance past recovery window -> OPEN transitions to HALF_OPEN
        breaker._opened_until_epoch = time.time() - 0.1
        assert breaker.before_call() is True
        assert breaker.state == CircuitState.HALF_OPEN

        # While max 1 probe is in-flight, concurrent 2nd caller short-circuits cleanly
        with pytest.raises(CircuitBreakerOpenError):
            breaker.before_call()

        # First probe succeeds (1/2) -> still HALF_OPEN; second probe closes circuit (2/2)
        breaker.record_success(is_probe=True)
        assert breaker.state == CircuitState.HALF_OPEN
        assert breaker.before_call() is True
        breaker.record_success(is_probe=True)
        assert breaker.state == CircuitState.CLOSED

    def test_half_open_probe_failure_reopens_circuit(self):
        breaker = ExternalCircuitBreaker(
            "reopen_breaker",
            failure_threshold=2,
            recovery_timeout_seconds=2,
            half_open_max_calls=2,
            success_threshold=2,
            redis_sync=False,
        )
        breaker.record_failure(ProviderErrorCategory.TRANSIENT)
        breaker.record_failure(ProviderErrorCategory.TRANSIENT)
        assert breaker.state == CircuitState.OPEN

        breaker._opened_until_epoch = time.time() - 0.1
        is_probe = breaker.before_call()
        assert is_probe is True
        breaker.record_failure(ProviderErrorCategory.QUOTA_EXHAUSTED, is_probe=is_probe)
        assert breaker.state == CircuitState.OPEN
        assert breaker.snapshot()["trips_total"] == 2

    def test_thread_safe_concurrent_failure_tracking(self):
        breaker = ExternalCircuitBreaker("concurrent_sync", failure_threshold=4, recovery_timeout_seconds=10, redis_sync=False)

        def _fail_once(_):
            try:
                breaker.execute_sync(lambda: (_ for _ in ()).throw(TimeoutError("503 Unavailable")), max_retries=0)
            except (ProviderTransientError, CircuitBreakerOpenError):
                pass

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(_fail_once, range(20)))

        snap = breaker.snapshot()
        assert snap["state"] == CircuitState.OPEN.value
        assert snap["short_circuits_total"] >= 1

    @pytest.mark.asyncio
    async def test_redis_sync_and_fail_soft_during_outage(self):
        stored: dict[str, str] = {}
        mock_client = AsyncMock()

        async def _set(k, v, ex=None):
            stored[k] = v
            return True

        async def _get(k):
            return stored.get(k)

        mock_client.set = _set
        mock_client.get = _get

        @asynccontextmanager
        async def _ok_ctx():
            yield mock_client

        breaker_a = ExternalCircuitBreaker("shared_llm", failure_threshold=2, recovery_timeout_seconds=20, redis_sync=True)
        breaker_b = ExternalCircuitBreaker("shared_llm", failure_threshold=2, recovery_timeout_seconds=20, redis_sync=True)

        with patch("app.core.resilience.redis_manager.client_context", _ok_ctx):
            await breaker_a.record_failure_async(ProviderErrorCategory.TRANSIENT)
            await breaker_a.record_failure_async(ProviderErrorCategory.TRANSIENT)
            assert breaker_a.state == CircuitState.OPEN

            # Independent worker pulls OPEN state from Redis without hitting provider
            with pytest.raises(CircuitBreakerOpenError):
                await breaker_b.before_call_async()

        # Redis outage does NOT crash async breaker probes
        @asynccontextmanager
        async def _down_ctx():
            raise RedisUnavailableError("Redis offline")
            yield  # pragma: no cover

        with patch("app.core.resilience.redis_manager.client_context", _down_ctx):
            await breaker_b.sync_from_redis()
            await breaker_b.push_to_redis()


# ==============================================================================
# 3. LLM Providers, Registry Failover, & FinOps MeteredAIService Integration
# ==============================================================================


class TestProviderAndMeteredResilience:
    def test_groq_provider_passes_timeout_and_retries_transient(self):
        mock_groq = MagicMock()
        mock_resp = MagicMock()
        mock_resp.choices = [MagicMock(message=MagicMock(content="Groq recovered."))]
        mock_resp.usage.prompt_tokens = 10
        mock_resp.usage.completion_tokens = 5
        mock_groq.chat.completions.create.side_effect = [
            TimeoutError("504 Gateway Timeout"),
            mock_resp,
        ]

        with patch("app.core.resilience.time.sleep"):
            provider = GroqProvider(client=mock_groq, model="openai/gpt-oss-120b")
            text_out, usage = provider.generate_text("Explain osmosis")

        assert text_out == "Groq recovered."
        assert usage.used_fallback is True
        assert mock_groq.chat.completions.create.call_count == 2
        assert mock_groq.chat.completions.create.call_args.kwargs["timeout"] == float(settings.LLM_REQUEST_TIMEOUT_SECONDS)

    def test_open_gemini_circuit_fails_over_instantly_and_4xx_skips_fallback(self):
        mock_gemini_client = MagicMock()
        mock_groq_client = MagicMock()
        groq_resp = MagicMock()
        groq_resp.choices = [MagicMock(message=MagicMock(content="Fallback response"))]
        groq_resp.usage.prompt_tokens = 10
        groq_resp.usage.completion_tokens = 10
        mock_groq_client.chat.completions.create.return_value = groq_resp

        reg = LLMProviderRegistry(
            primary_provider=GeminiProvider(client=mock_gemini_client),
            fallback_provider=GroqProvider(client=mock_groq_client),
        )

        # Trip Gemini circuit OPEN
        gemini_breaker = get_circuit_breaker("gemini_llm")
        for _ in range(gemini_breaker.failure_threshold):
            gemini_breaker.record_failure(ProviderErrorCategory.TRANSIENT, TimeoutError("503"))
        assert gemini_breaker.state == CircuitState.OPEN

        # Registry routes immediately to Groq without touching mock_gemini_client
        out, usage = reg.generate_text("Help me study")
        assert out == "Fallback response"
        assert usage.provider == "groq"
        mock_gemini_client.models.generate_content.assert_not_called()

        # Reset & verify permanent 400 error does NOT invoke Groq fallback or increment trips
        gemini_breaker.reset()
        mock_groq_client.chat.completions.create.reset_mock()

        class _BadReq(Exception):
            status_code = 400

        mock_gemini_client.models.generate_content.side_effect = _BadReq("Bad prompt")
        with pytest.raises(ProviderPermanentError):
            reg.generate_text("Bad input")
        mock_groq_client.chat.completions.create.assert_not_called()
        assert gemini_breaker.snapshot()["failure_count"] == 0

    @pytest.mark.asyncio
    async def test_metered_ai_service_zero_uncertain_exposure_on_open_circuit(self):
        gemini_breaker = get_circuit_breaker("gemini_llm")
        for _ in range(gemini_breaker.failure_threshold):
            gemini_breaker.record_failure(ProviderErrorCategory.TRANSIENT, TimeoutError("503"))

        mock_engine = MagicMock()
        res_snap = MagicMock(id=uuid.uuid4(), institution_id=uuid.uuid4())
        att1_snap = MagicMock(id=uuid.uuid4())
        att2_snap = MagicMock(id=uuid.uuid4())

        mock_engine.admit_and_reserve = AsyncMock(return_value=SimpleNamespace(reservation=res_snap))
        mock_engine.begin_provider_dispatch = AsyncMock(side_effect=[(res_snap, att1_snap), (res_snap, att2_snap)])
        mock_engine.record_attempt_outcome = AsyncMock(side_effect=[(res_snap, att1_snap), (res_snap, MagicMock(id=att2_snap.id, provider="groq", model="openai/gpt-oss-120b", input_tokens=15, output_tokens=20, latency_ms=10, is_fallback=True))])
        mock_engine.finalize_reservation = AsyncMock(return_value=SimpleNamespace(reservation=res_snap, attempts=[]))

        mock_groq_client = MagicMock()
        groq_resp = MagicMock()
        groq_resp.choices = [MagicMock(message=MagicMock(content="Groq metered success"))]
        groq_resp.usage.prompt_tokens = 15
        groq_resp.usage.completion_tokens = 20
        mock_groq_client.chat.completions.create.return_value = groq_resp

        reg = LLMProviderRegistry(
            primary_provider=GeminiProvider(client=MagicMock()),
            fallback_provider=GroqProvider(client=mock_groq_client),
        )
        metered_svc = MeteredAIService(engine=mock_engine, provider_registry=reg)
        ctx = MeteredRequestContext(
            institution_id=res_snap.institution_id,
            user_id=uuid.uuid4(),
            endpoint="portal-assistant/chat",
        )

        with patch("app.observability.quota.service.ObservabilityAdapter.record_attempt_telemetry", new=AsyncMock()):
            result = await metered_svc.execute_text_generation(ctx, "Hello tutor")

        assert result.text == "Groq metered success"
        # Crucially: Attempt 1 was FAILED_CONFIRMED with 0 tokens (is_uncertain=False), NOT TIMEOUT_UNCERTAIN!
        first_outcome_kwargs = mock_engine.record_attempt_outcome.call_args_list[0].kwargs
        assert first_outcome_kwargs["status"] == "FAILED_CONFIRMED"
        assert first_outcome_kwargs["input_tokens"] == 0
        assert first_outcome_kwargs["output_tokens"] == 0


# ==============================================================================
# 4. Embeddings, SMTP, RAG Worker & Parent Report Worker Resilience
# ==============================================================================


class TestWorkerAndTransportResilience:
    def test_embedding_function_retries_transient_error(self):
        mock_embed_resp = MagicMock()
        mock_embed_resp.embeddings = [MagicMock(values=[0.1, 0.2, 0.3])]
        mock_client = MagicMock()
        mock_client.models.embed_content.side_effect = [TimeoutError("503 Unavailable"), mock_embed_resp]

        with patch("app.core.resilience.time.sleep"):
            vectors = embed_contents_with_resilience(
                mock_client,
                model="gemini-embedding-001",
                contents=["wave optics"],
            )
            assert vectors == [[0.1, 0.2, 0.3]]
            assert mock_client.models.embed_content.call_count == 2

    def test_send_email_direct_respects_tls_and_optional_login(self):
        mock_smtp_instance = MagicMock()
        mock_smtp_cm = MagicMock()
        mock_smtp_cm.__enter__.return_value = mock_smtp_instance

        with (
            patch.object(settings, "SMTP_HOST", "mailpit.local"),
            patch.object(settings, "SMTP_PORT", 1025),
            patch.object(settings, "SMTP_USE_TLS", False),
            patch.object(settings, "SMTP_USER", ""),
            patch.object(settings, "SMTP_TIMEOUT_SECONDS", 7),
            patch("smtplib.SMTP", return_value=mock_smtp_cm) as smtp_cls,
        ):
            res = send_email_direct("p@example.com", "Subj", "Body")
            assert res == {"status": "sent"}
            smtp_cls.assert_called_once_with("mailpit.local", 1025, timeout=7)
            mock_smtp_instance.starttls.assert_not_called()
            mock_smtp_instance.login.assert_not_called()
            mock_smtp_instance.sendmail.assert_called_once()

    @pytest.mark.asyncio
    async def test_smtp_circuit_isolates_550_and_trips_on_relay_failures(self):
        smtp_breaker = get_circuit_breaker("smtp_delivery")

        # 1. Bad recipient (550) raises NonRetryableJobError without advancing SMTP breaker
        with (
            patch.object(settings, "SMTP_HOST", "smtp.relay.test"),
            patch("app.jobs.email.send_email_direct", side_effect=smtplib.SMTPRecipientsRefused({})),
        ):
            for _ in range(6):
                with pytest.raises(NonRetryableJobError):
                    await send_email_async(to_email="bad@example.com", subject="S", body="B")
        assert smtp_breaker.state == CircuitState.CLOSED
        assert smtp_breaker.snapshot()["failure_count"] == 0

        # 2. Repeated 421 relay outages trip SMTP breaker -> fast EmailDeliveryTransientError
        with (
            patch.object(settings, "SMTP_HOST", "smtp.relay.test"),
            patch("app.jobs.email.send_email_direct", return_value={"status": "error", "detail": "421 Busy"}) as mock_send,
        ):
            for _ in range(smtp_breaker.failure_threshold):
                with pytest.raises(EmailDeliveryTransientError):
                    await send_email_async(to_email="ok@example.com", subject="S", body="B")
            assert smtp_breaker.state == CircuitState.OPEN
            calls_before_open = mock_send.call_count

            with pytest.raises(EmailDeliveryTransientError, match="SMTP circuit open"):
                await send_email_async(to_email="ok@example.com", subject="S", body="B")
            assert mock_send.call_count == calls_before_open

    @pytest.mark.asyncio
    async def test_rag_worker_keeps_queued_on_transient_retry_and_fails_on_permanent(self, tmp_path):
        pdf = tmp_path / "doc.pdf"
        pdf.write_bytes(b"%PDF-1.4")
        inst_id = uuid.uuid4()
        mat_id = uuid.uuid4()

        def _make_mat():
            return SimpleNamespace(
                id=mat_id,
                institution_id=inst_id,
                teacher_id=uuid.uuid4(),
                subject="Physics",
                title="Mechanics",
                file_path=str(pdf),
                extracted_text="Force = mass * acceleration",
                extraction_method="pdf_text",
                ingestion_status="QUEUED",
                ingestion_error=None,
                ingested_at=None,
            )

        # Transient error on attempt 1 keeps status QUEUED for retry
        mat_transient = _make_mat()
        res1 = MagicMock()
        res1.scalar_one_or_none.return_value = mat_transient
        res2 = MagicMock()
        res2.scalar_one_or_none.return_value = mat_transient
        mock_db = AsyncMock()
        mock_db.execute = AsyncMock(side_effect=[res1, res2])
        ctx1 = JobExecutionContext(
            job_id=uuid.uuid4(),
            institution_id=inst_id,
            job_type="rag.ingest_study_material",
            payload={"material_id": str(mat_id), "content_type": "application/pdf"},
            attempt_number=1,
            attempt_id=uuid.uuid4(),
            worker_id="w1",
            db=mock_db,
        )
        with patch("app.rag.jobs.ingest_study_material", side_effect=ProviderTransientError("503")):
            with pytest.raises(ProviderTransientError):
                await handle_rag_ingest_study_material(ctx1)
        assert mat_transient.ingestion_status == "QUEUED"
        assert "Retry scheduled" in (mat_transient.ingestion_error or "")

        # Permanent error marks FAILED and converts to NonRetryableJobError immediately
        mat_perm = _make_mat()
        res3 = MagicMock()
        res3.scalar_one_or_none.return_value = mat_perm
        res4 = MagicMock()
        res4.scalar_one_or_none.return_value = mat_perm
        mock_db2 = AsyncMock()
        mock_db2.execute = AsyncMock(side_effect=[res3, res4])
        with patch("app.rag.jobs.ingest_study_material", side_effect=ProviderPermanentError("400 Invalid")):
            with pytest.raises(NonRetryableJobError):
                await handle_rag_ingest_study_material(ctx1._replace(db=mock_db2) if hasattr(ctx1, "_replace") else JobExecutionContext(
                    job_id=ctx1.job_id, institution_id=inst_id, job_type=ctx1.job_type, payload=ctx1.payload,
                    attempt_number=1, attempt_id=ctx1.attempt_id, worker_id="w1", db=mock_db2
                ))
        assert mat_perm.ingestion_status == "FAILED"

    @pytest.mark.asyncio
    async def test_parent_report_worker_classifies_permanent_vs_transient_errors(self):
        inst_id = uuid.uuid4()
        student_id = uuid.uuid4()
        student_row = (SimpleNamespace(id=student_id, name="Aarav"), SimpleNamespace(parent_email="p@school.edu"))
        mock_res = MagicMock()
        mock_res.first.return_value = student_row
        mock_db = AsyncMock()
        mock_db.execute = AsyncMock(return_value=mock_res)

        ctx = JobExecutionContext(
            job_id=uuid.uuid4(),
            institution_id=inst_id,
            job_type="reports.generate_and_send_parent_report",
            payload={"student_id": str(student_id), "generated_by_user_id": str(uuid.uuid4())},
            attempt_number=1,
            attempt_id=uuid.uuid4(),
            worker_id="w1",
            db=mock_db,
        )

        # Permanent wrapped LLM error -> NonRetryableJobError
        perm_wrapped = ParentReportGenerationError("failed")
        perm_wrapped.__cause__ = ProviderPermanentError("401 Invalid API key")
        with patch("app.reports.jobs.generate_and_send_report", new=AsyncMock(side_effect=perm_wrapped)):
            with pytest.raises(NonRetryableJobError):
                await handle_generate_and_send_parent_report(ctx)

        # Transient delivery failure (421) -> retryable exception propagated
        with patch(
            "app.reports.jobs.generate_and_send_report",
            new=AsyncMock(side_effect=ParentReportDeliveryError("421 Try again later")),
        ):
            with pytest.raises(ParentReportDeliveryError):
                await handle_generate_and_send_parent_report(ctx)

        # Permanent SMTP refusal -> NonRetryableJobError
        with patch(
            "app.reports.jobs.generate_and_send_report",
            new=AsyncMock(side_effect=ParentReportDeliveryError("550 User unknown")),
        ):
            with pytest.raises(NonRetryableJobError):
                await handle_generate_and_send_parent_report(ctx)
