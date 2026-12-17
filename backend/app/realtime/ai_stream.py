"""
backend/app/realtime/ai_stream.py

Phase 9 Step 9.4: Bidirectional WebSocket Portal Assistant Streaming Coordinator.

Invariants preserved identically to HTTP SSE (`/agents/portal-assistant/chat/stream`):
- Distributed sliding-window rate limit (`ai_query_limiter`)
- Durable session lease checkout & fenced atomic commit (`_checkout_portal_lease` / `commit_turn_atomic`)
- Zero database connections held open during LLM inference or token flushing
- Distributed Redis 10-stream institutional concurrency ceiling (`institutional_stream_manager`, P6-04-01)
- Lookahead overlap validation (`StreamingValidationBuffer`) holding trailing 384 chars against prompt leaks
- Non-blocking task execution so `ai.cancel`, `system.ping`/`pong`, and disconnects interrupt immediately
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import uuid
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException
from pydantic import ValidationError

from app.agents.dependencies import get_session_store
from app.agents.portal_assistant import (
    chat_with_portal_assistant,
    current_generation_fence,
    current_generation_owner_token,
)
from app.agents.router import (
    _checkout_portal_lease,
    _log_portal_telemetry,
    _release_lease_when_quiescent,
    _resolve_effective_store,
    normalize_session_id,
)
from app.agents.session_store import AbstractSessionStore, FencedCommitPreemptedError
from app.agents.task_registry import SessionTaskTrackingRegistry
from app.core.config import settings
from app.core.rate_limiter import ai_query_limiter
from app.core.worker_pool import WorkerCapacityExhaustedError
from app.guardrails.streaming_buffer import (
    ConcurrentStreamLimitExceededError,
    StreamingValidationBuffer,
    StreamTerminalState,
    institutional_stream_manager,
)
from app.observability.metrics import record_ws_ai_stream
from app.observability.quota import (
    MeteredRequestContext,
    get_current_metered_context,
    metered_execution_context,
)
from app.observability.quota.errors import (
    MissingUsagePolicyPendingError,
    PricingVersionNotFoundError,
    QuotaExceededError,
    TenantQuotaNotConfiguredError,
    TenantQuotaSuspendedError,
)
from app.realtime.connection import ManagedConnection
from app.realtime.manager import websocket_manager
from app.realtime.schemas import (
    WSAICancelPayload,
    WSAIQueryPayload,
    WSInboundEnvelope,
    build_ai_done_envelope,
    build_ai_error_envelope,
    build_ai_started_envelope,
    build_ai_token_envelope,
)

logger = logging.getLogger("app.realtime.ai_stream")

_DEFAULT_CHUNK_STEP_CHARS = 48
_GENERATION_DEADLINE_SECONDS = 35.0


def _safe_parse_uuid(val: Any) -> uuid.UUID | None:
    if not val:
        return None
    if isinstance(val, uuid.UUID):
        return val
    try:
        return uuid.UUID(str(val))
    except (ValueError, TypeError, AttributeError):
        return None


@dataclass
class _ActiveWSStreamTurn:
    connection_id: str
    session_id: str
    client_turn_id: str
    task: asyncio.Task[None]


class WSAssistantCoordinator:
    """Manages active asynchronous AI generation streams per WebSocket connection."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._active_turns: dict[str, _ActiveWSStreamTurn] = {}

    def _resolve_store(self, conn: ManagedConnection) -> AbstractSessionStore:
        app_obj = getattr(conn.websocket, "app", None)
        overrides = getattr(app_obj, "dependency_overrides", {}) or {}
        store_factory = overrides.get(get_session_store, get_session_store)
        raw_store = store_factory()
        return _resolve_effective_store(app_obj, raw_store)

    async def has_active_turn(self, connection_id: str) -> bool:
        async with self._lock:
            turn = self._active_turns.get(connection_id)
            return turn is not None and not turn.task.done()

    async def handle_prompt(
        self,
        conn: ManagedConnection,
        envelope: WSInboundEnvelope,
    ) -> None:
        corr_id = envelope.correlation_id or conn.correlation_id
        try:
            payload = WSAIQueryPayload.model_validate(envelope.payload)
        except ValidationError as exc:
            websocket_manager.enqueue_envelope(
                conn,
                build_ai_error_envelope(
                    session_id=envelope.payload.get("session_id")
                    if isinstance(envelope.payload, dict)
                    else None,
                    client_turn_id=None,
                    code="INVALID_PAYLOAD",
                    detail=exc.errors()[0].get("msg", "Invalid ai.prompt payload."),
                    correlation_id=corr_id,
                ),
            )
            return

        client_turn_id = payload.client_turn_id or str(uuid.uuid4())

        async with self._lock:
            existing = self._active_turns.get(conn.connection_id)
        if existing is not None and not existing.task.done():
            if not payload.cancel_previous:
                websocket_manager.enqueue_envelope(
                    conn,
                    build_ai_error_envelope(
                        session_id=payload.session_id,
                        client_turn_id=client_turn_id,
                        code="CONCURRENT_GENERATION",
                        detail="An AI response is already streaming. Cancel it before sending a new prompt.",
                        correlation_id=corr_id,
                    ),
                )
                return
            existing.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, TimeoutError, Exception):
                await asyncio.wait_for(asyncio.shield(existing.task), timeout=2.5)

        async with self._lock:
            task = asyncio.create_task(
                self._execute_ws_turn(
                    conn=conn,
                    payload=payload,
                    client_turn_id=client_turn_id,
                    correlation_id=corr_id,
                ),
                name=f"ws-ai-{conn.connection_id[:8]}",
            )
            turn = _ActiveWSStreamTurn(
                connection_id=conn.connection_id,
                session_id=payload.session_id,
                client_turn_id=client_turn_id,
                task=task,
            )
            self._active_turns[conn.connection_id] = turn

            def _cleanup_done(done_task: asyncio.Task[None]) -> None:
                current = self._active_turns.get(conn.connection_id)
                if current is not None and current.task is done_task:
                    self._active_turns.pop(conn.connection_id, None)

            task.add_done_callback(_cleanup_done)

    async def handle_cancel(
        self,
        conn: ManagedConnection,
        envelope: WSInboundEnvelope,
    ) -> bool:
        corr_id = envelope.correlation_id or conn.correlation_id
        try:
            payload = WSAICancelPayload.model_validate(envelope.payload)
        except ValidationError as exc:
            websocket_manager.enqueue_envelope(
                conn,
                build_ai_error_envelope(
                    session_id=None,
                    client_turn_id=None,
                    code="INVALID_PAYLOAD",
                    detail=exc.errors()[0].get("msg", "Invalid ai.cancel payload."),
                    correlation_id=corr_id,
                ),
            )
            return False

        async with self._lock:
            active = self._active_turns.get(conn.connection_id)

        if active is None or active.task.done():
            return False
        if payload.session_id and payload.session_id != active.session_id:
            return False
        if payload.client_turn_id and payload.client_turn_id != active.client_turn_id:
            return False

        active.task.cancel()
        return True

    async def cancel_for_disconnect(self, connection_id: str) -> None:
        async with self._lock:
            active = self._active_turns.pop(connection_id, None)
        if active is not None and not active.task.done():
            active.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, TimeoutError, Exception):
                await asyncio.wait_for(active.task, timeout=2.5)

    def _emit_error_and_fail(
        self,
        conn: ManagedConnection,
        *,
        session_id: str,
        client_turn_id: str,
        code: str,
        detail: str,
        correlation_id: str,
        metric_outcome: str = "failed",
    ) -> None:
        record_ws_ai_stream(metric_outcome)
        if not conn.is_closed:
            websocket_manager.enqueue_envelope(
                conn,
                build_ai_error_envelope(
                    session_id=session_id,
                    client_turn_id=client_turn_id,
                    code=code,
                    detail=detail,
                    correlation_id=correlation_id,
                ),
            )
            websocket_manager.enqueue_envelope(
                conn,
                build_ai_done_envelope(
                    session_id=session_id,
                    client_turn_id=client_turn_id,
                    status="FAILED",
                    detail=detail,
                    correlation_id=correlation_id,
                ),
            )

    async def _flush_safe_tokens(
        self,
        conn: ManagedConnection,
        *,
        answer_text: str,
        session_id: str,
        client_turn_id: str,
        correlation_id: str,
    ) -> tuple[StreamingValidationBuffer, str | None, StreamTerminalState, str]:
        validation_buffer = StreamingValidationBuffer(
            lookahead_chars=getattr(settings, "STREAMING_LOOKAHEAD_CHARS", 384),
        )
        for idx in range(0, len(answer_text), _DEFAULT_CHUNK_STEP_CHARS):
            if conn.is_closed:
                raise asyncio.CancelledError("WebSocket closed during token streaming.")
            chunk = answer_text[idx : idx + _DEFAULT_CHUNK_STEP_CHARS]
            safe_chunk, stream_state = validation_buffer.push_token(chunk)
            if safe_chunk:
                enqueued = websocket_manager.enqueue_envelope(
                    conn,
                    build_ai_token_envelope(
                        session_id=session_id,
                        client_turn_id=client_turn_id,
                        delta=safe_chunk,
                        correlation_id=correlation_id,
                    ),
                )
                if not enqueued:
                    raise asyncio.CancelledError("WebSocket outbound buffer aborted stream.")
            if stream_state in (
                StreamTerminalState.BLOCKED.value,
                StreamTerminalState.TRUNCATED.value,
            ):
                break
            await asyncio.sleep(0)

        trailing_chunk, terminal_state, persisted_text = validation_buffer.finalize()
        if trailing_chunk and not conn.is_closed:
            websocket_manager.enqueue_envelope(
                conn,
                build_ai_token_envelope(
                    session_id=session_id,
                    client_turn_id=client_turn_id,
                    delta=trailing_chunk,
                    correlation_id=correlation_id,
                ),
            )
        return validation_buffer, trailing_chunk, terminal_state, persisted_text

    async def _execute_ws_turn(
        self,
        *,
        conn: ManagedConnection,
        payload: WSAIQueryPayload,
        client_turn_id: str,
        correlation_id: str,
    ) -> None:
        identity = conn.identity
        if identity is None:
            return

        institution_id = identity.institution_id
        user_id = identity.user_id
        app_obj = getattr(conn.websocket, "app", None)

        try:
            allowed_rl, _, _, _ = await ai_query_limiter.check_and_consume(
                bucket_id=f"{institution_id}:{user_id}",
                institution_id=institution_id,
            )
        except HTTPException as rl_exc:
            self._emit_error_and_fail(
                conn,
                session_id=payload.session_id,
                client_turn_id=client_turn_id,
                code="RATE_LIMIT_UNAVAILABLE",
                detail=str(rl_exc.detail),
                correlation_id=correlation_id,
                metric_outcome="rate_limited",
            )
            return

        if not allowed_rl:
            self._emit_error_and_fail(
                conn,
                session_id=payload.session_id,
                client_turn_id=client_turn_id,
                code="RATE_LIMIT_EXCEEDED",
                detail=ai_query_limiter.detail_message,
                correlation_id=correlation_id,
                metric_outcome="rate_limited",
            )
            return

        try:
            session_uuid = normalize_session_id(payload.session_id)
            effective_store = self._resolve_store(conn)
            lease_result = await _checkout_portal_lease(
                effective_store,
                session_uuid=session_uuid,
                institution_id=institution_id,
                user_id=user_id,
                client_turn_id=client_turn_id,
            )
        except HTTPException as checkout_exc:
            self._emit_error_and_fail(
                conn,
                session_id=payload.session_id,
                client_turn_id=client_turn_id,
                code=f"HTTP_{checkout_exc.status_code}",
                detail=str(checkout_exc.detail),
                correlation_id=correlation_id,
            )
            return

        if lease_result.is_cached and lease_result.cached_response:
            cached_answer = lease_result.cached_response.get("answer", "")
            websocket_manager.enqueue_envelope(
                conn,
                build_ai_started_envelope(
                    session_id=payload.session_id,
                    client_turn_id=client_turn_id,
                    correlation_id=correlation_id,
                ),
            )
            if cached_answer:
                websocket_manager.enqueue_envelope(
                    conn,
                    build_ai_token_envelope(
                        session_id=payload.session_id,
                        client_turn_id=client_turn_id,
                        delta=cached_answer,
                        correlation_id=correlation_id,
                    ),
                )
            websocket_manager.enqueue_envelope(
                conn,
                build_ai_done_envelope(
                    session_id=payload.session_id,
                    client_turn_id=client_turn_id,
                    status=StreamTerminalState.COMPLETED.value,
                    token_count=len(cached_answer.split()),
                    grounded=lease_result.cached_response.get("metadata", {}).get("grounded"),
                    correlation_id=correlation_id,
                ),
            )
            record_ws_ai_stream("completed")
            return

        metered_ctx = None
        if settings.ENABLE_TENANT_AI_QUOTAS or get_current_metered_context() is not None:
            metered_ctx = MeteredRequestContext(
                institution_id=institution_id,
                user_id=user_id,
                endpoint="portal-assistant/ws/stream",
                usage_category="interactive_ai",
                idempotency_key=f"{client_turn_id}:portal_assistant_ws_stream",
            )
        elif settings.is_production:
            await effective_store.release_generation_lease(
                session_id=session_uuid,
                institution_id=institution_id,
                user_id=user_id,
                fence=lease_result.fence,
                owner_token=lease_result.owner_token,
            )
            self._emit_error_and_fail(
                conn,
                session_id=payload.session_id,
                client_turn_id=client_turn_id,
                code="QUOTAS_UNCONFIGURED",
                detail="Tenant AI quotas are disabled or unconfigured in production.",
                correlation_id=correlation_id,
                metric_outcome="quota_denied",
            )
            return

        try:
            stream_reservation = await institutional_stream_manager.acquire_reservation(
                institution_id,
                lease_ttl_seconds=getattr(settings, "STREAM_LEASE_TTL_SECONDS", 90),
            )
        except ConcurrentStreamLimitExceededError as cap_exc:
            await effective_store.release_generation_lease(
                session_id=session_uuid,
                institution_id=institution_id,
                user_id=user_id,
                fence=lease_result.fence,
                owner_token=lease_result.owner_token,
            )
            self._emit_error_and_fail(
                conn,
                session_id=payload.session_id,
                client_turn_id=client_turn_id,
                code="STREAM_CAPACITY_EXCEEDED",
                detail=str(cap_exc),
                correlation_id=correlation_id,
                metric_outcome="stream_capped",
            )
            return

        token_fence = current_generation_fence.set(lease_result.fence)
        token_owner = current_generation_owner_token.set(lease_result.owner_token)
        lease_finalized = False
        gen_task: asyncio.Task[Any] | None = None
        heartbeat_task: asyncio.Task[None] | None = None

        async def _stream_heartbeat() -> None:
            interval = max(1, int(getattr(settings, "STREAM_HEARTBEAT_INTERVAL_SECONDS", 25)))
            try:
                while True:
                    await asyncio.sleep(interval)
                    await institutional_stream_manager.renew_reservation(stream_reservation)
            except asyncio.CancelledError:
                pass

        async def _run_portal_generation() -> dict[str, Any]:
            portal_kwargs: dict[str, Any] = {
                "session_id": payload.session_id,
                "query": payload.query,
                "tenant_id": str(institution_id),
                "user_id": user_id,
            }
            if lease_result.history:
                portal_kwargs["history"] = lease_result.history

            if metered_ctx is not None:
                with metered_execution_context(metered_ctx):
                    res = chat_with_portal_assistant(**portal_kwargs)
                    return await res if inspect.iscoroutine(res) else res
            res = chat_with_portal_assistant(**portal_kwargs)
            return await res if inspect.iscoroutine(res) else res

        try:
            websocket_manager.enqueue_envelope(
                conn,
                build_ai_started_envelope(
                    session_id=payload.session_id,
                    client_turn_id=client_turn_id,
                    correlation_id=correlation_id,
                ),
            )

            gen_task = asyncio.create_task(_run_portal_generation())
            SessionTaskTrackingRegistry.register_task(
                institution_id=institution_id,
                session_id=session_uuid,
                task=gen_task,
                fence=lease_result.fence,
                owner_token=lease_result.owner_token,
            )
            await asyncio.sleep(0)
            heartbeat_task = asyncio.create_task(_stream_heartbeat())

            result = await asyncio.wait_for(
                asyncio.shield(gen_task),
                timeout=_GENERATION_DEADLINE_SECONDS,
            )

            is_blocked = bool(result.get("blocked", False))
            is_failed = result.get("status") == "FAILED"

            if is_blocked:
                block_reason = result.get("block_reason") or "POLICY_VIOLATION"
                with contextlib.suppress(FencedCommitPreemptedError):
                    await effective_store.commit_turn_atomic(
                        session_id=session_uuid,
                        institution_id=institution_id,
                        user_id=user_id,
                        client_turn_id=client_turn_id,
                        fence=lease_result.fence,
                        owner_token=lease_result.owner_token,
                        user_message=payload.query,
                        assistant_message=result["answer"],
                        llm_usage=result.get("llm_usage"),
                        trace_id=_safe_parse_uuid(result.get("trace_id")),
                        status="BLOCKED",
                        metadata={"grounded": False, "block_reason": block_reason},
                    )
                    lease_finalized = True
                if not conn.is_closed:
                    websocket_manager.enqueue_envelope(
                        conn,
                        build_ai_done_envelope(
                            session_id=payload.session_id,
                            client_turn_id=client_turn_id,
                            status=StreamTerminalState.BLOCKED.value,
                            block_reason=block_reason,
                            correlation_id=correlation_id,
                        ),
                    )
                record_ws_ai_stream("blocked")
                await _log_portal_telemetry(
                    app_obj=app_obj,
                    institution_id=institution_id,
                    user_id=user_id,
                    session_id_raw=payload.session_id,
                    session_uuid=session_uuid,
                    query_text=payload.query,
                    result=result,
                    is_blocked=True,
                )
                return

            if is_failed:
                self._emit_error_and_fail(
                    conn,
                    session_id=payload.session_id,
                    client_turn_id=client_turn_id,
                    code="GENERATION_FAILED",
                    detail=result.get("answer") or "Generation failed.",
                    correlation_id=correlation_id,
                )
                return

            answer_text = result.get("answer", "") or ""
            validation_buffer, _, terminal_state, persisted_text = await self._flush_safe_tokens(
                conn,
                answer_text=answer_text,
                session_id=payload.session_id,
                client_turn_id=client_turn_id,
                correlation_id=correlation_id,
            )

            if terminal_state == StreamTerminalState.BLOCKED:
                block_reason = validation_buffer.block_reason or "METAPROMPT_LEAK_DETECTED"
                with contextlib.suppress(FencedCommitPreemptedError):
                    await effective_store.commit_turn_atomic(
                        session_id=session_uuid,
                        institution_id=institution_id,
                        user_id=user_id,
                        client_turn_id=client_turn_id,
                        fence=lease_result.fence,
                        owner_token=lease_result.owner_token,
                        user_message=payload.query,
                        assistant_message="[Blocked by streaming output guardrail]",
                        llm_usage=result.get("llm_usage"),
                        trace_id=_safe_parse_uuid(result.get("trace_id")),
                        status="BLOCKED",
                        metadata={"grounded": False, "block_reason": block_reason},
                    )
                    lease_finalized = True
                if not conn.is_closed:
                    websocket_manager.enqueue_envelope(
                        conn,
                        build_ai_done_envelope(
                            session_id=payload.session_id,
                            client_turn_id=client_turn_id,
                            status=StreamTerminalState.BLOCKED.value,
                            block_reason=block_reason,
                            correlation_id=correlation_id,
                        ),
                    )
                record_ws_ai_stream("blocked")
                await _log_portal_telemetry(
                    app_obj=app_obj,
                    institution_id=institution_id,
                    user_id=user_id,
                    session_id_raw=payload.session_id,
                    session_uuid=session_uuid,
                    query_text=payload.query,
                    result=result,
                    is_blocked=True,
                )
                return

            with contextlib.suppress(FencedCommitPreemptedError):
                await effective_store.commit_turn_atomic(
                    session_id=session_uuid,
                    institution_id=institution_id,
                    user_id=user_id,
                    client_turn_id=client_turn_id,
                    fence=lease_result.fence,
                    owner_token=lease_result.owner_token,
                    user_message=payload.query,
                    assistant_message=persisted_text,
                    llm_usage=result.get("llm_usage"),
                    trace_id=_safe_parse_uuid(result.get("trace_id")),
                    status="COMPLETED",
                    metadata={
                        "grounded": result.get("grounded", False),
                        "truncated": terminal_state == StreamTerminalState.TRUNCATED,
                    },
                )
                lease_finalized = True

            if not conn.is_closed:
                websocket_manager.enqueue_envelope(
                    conn,
                    build_ai_done_envelope(
                        session_id=payload.session_id,
                        client_turn_id=client_turn_id,
                        status=terminal_state.value,
                        token_count=validation_buffer.token_count,
                        grounded=bool(result.get("grounded", False)),
                        correlation_id=correlation_id,
                    ),
                )
            record_ws_ai_stream(
                "truncated" if terminal_state == StreamTerminalState.TRUNCATED else "completed"
            )
            await _log_portal_telemetry(
                app_obj=app_obj,
                institution_id=institution_id,
                user_id=user_id,
                session_id_raw=payload.session_id,
                session_uuid=session_uuid,
                query_text=payload.query,
                result=result,
                is_blocked=False,
            )
        except asyncio.CancelledError:
            if gen_task is not None and not gen_task.done():
                gen_task.cancel()
            record_ws_ai_stream("cancelled")
            if not conn.is_closed:
                websocket_manager.enqueue_envelope(
                    conn,
                    build_ai_done_envelope(
                        session_id=payload.session_id,
                        client_turn_id=client_turn_id,
                        status="CANCELLED",
                        detail="Generation cancelled by client.",
                        correlation_id=correlation_id,
                    ),
                )
        except (
            QuotaExceededError,
            TenantQuotaNotConfiguredError,
            TenantQuotaSuspendedError,
            PricingVersionNotFoundError,
            MissingUsagePolicyPendingError,
        ) as quota_err:
            self._emit_error_and_fail(
                conn,
                session_id=payload.session_id,
                client_turn_id=client_turn_id,
                code=getattr(quota_err, "code", "QUOTA_EXCEEDED"),
                detail=str(quota_err),
                correlation_id=correlation_id,
                metric_outcome="quota_denied",
            )
        except TimeoutError:
            if gen_task is not None and not gen_task.done():
                gen_task.cancel()
            self._emit_error_and_fail(
                conn,
                session_id=payload.session_id,
                client_turn_id=client_turn_id,
                code="GENERATION_TIMEOUT",
                detail="Generation timed out at router deadline.",
                correlation_id=correlation_id,
            )
        except WorkerCapacityExhaustedError as pool_err:
            self._emit_error_and_fail(
                conn,
                session_id=payload.session_id,
                client_turn_id=client_turn_id,
                code="WORKER_CAPACITY_EXHAUSTED",
                detail=str(pool_err),
                correlation_id=correlation_id,
            )
        except Exception as exc:
            logger.error(
                "Unexpected WebSocket AI stream failure in session %s: %s",
                session_uuid,
                exc,
                exc_info=True,
            )
            self._emit_error_and_fail(
                conn,
                session_id=payload.session_id,
                client_turn_id=client_turn_id,
                code="INTERNAL_STREAM_ERROR",
                detail="An unexpected error occurred during AI streaming.",
                correlation_id=correlation_id,
            )
        finally:
            if heartbeat_task is not None and not heartbeat_task.done():
                heartbeat_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await heartbeat_task
            with contextlib.suppress(Exception):
                await asyncio.shield(
                    institutional_stream_manager.release_reservation(stream_reservation)
                )
            if not lease_finalized:
                with contextlib.suppress(Exception):
                    await asyncio.shield(
                        _release_lease_when_quiescent(
                            store_ref=effective_store,
                            session_id=session_uuid,
                            institution_id=institution_id,
                            user_id=user_id,
                            fence=lease_result.fence,
                            owner_token=lease_result.owner_token,
                            gen_task_ref=gen_task,
                        )
                    )
            current_generation_fence.reset(token_fence)
            current_generation_owner_token.reset(token_owner)


ws_assistant_coordinator = WSAssistantCoordinator()
