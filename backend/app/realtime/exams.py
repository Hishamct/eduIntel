"""
backend/app/realtime/exams.py

Phase 9 Step 9.6: Live Examinations WebSocket Coordinator & Server-Authoritative Timer Loop.

Invariants:
- Server PostgreSQL `clock_timestamp()` & `ends_at` define the authoritative deadline.
- Every DB check runs inside a short-lived tenant-RLS session (`app.current_institution_id`)
  which closes completely BEFORE emitting WebSocket frames or touching Redis.
- Countdown timer tasks use Redis `SET NX EX` dedupe (fail-soft) across pods, auto-close
  expired exams cleanly in PG, and drain deterministically on shutdown.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import uuid
from datetime import UTC, datetime

from pydantic import ValidationError
from redis.exceptions import RedisError
from sqlalchemy import text

from app.core.database import AsyncSessionLocal
from app.core.redis import RedisUnavailableError, build_redis_key, redis_manager
from app.exams.schemas import LiveExamStateRead
from app.exams.service import (
    ExamDomainError,
    end_live_exam,
    get_exam_state_snapshot,
    submit_exam_answer,
)
from app.observability.metrics import record_ws_drop, record_ws_exam_event
from app.realtime.auth import _open_short_lived_db_session
from app.realtime.classroom import normalize_room_id
from app.realtime.connection import ManagedConnection
from app.realtime.manager import websocket_manager
from app.realtime.schemas import (
    WSEnvelope,
    WSExamSubmitPayload,
    WSExamSyncPayload,
    build_error_envelope,
    build_exam_ended_envelope,
    build_exam_progress_envelope,
    build_exam_question_envelope,
    build_exam_receipt_envelope,
    build_exam_started_envelope,
    build_exam_state_envelope,
    build_exam_tick_envelope,
)

logger = logging.getLogger("app.realtime.exams")


def _tick_interval_for_remaining(seconds_remaining: int) -> float:
    return 1.0 if seconds_remaining <= 15 else 5.0


class ExamRealtimeCoordinator:
    """Coordinates live exam broadcasts, WS answer submissions, reconnect syncs, and timers."""

    def __init__(self) -> None:
        self._timer_tasks: dict[str, asyncio.Task[None]] = {}

    @staticmethod
    def _timer_key(institution_id: str, exam_id: str) -> str:
        return f"{institution_id}:{exam_id}"

    @staticmethod
    def _send_error(
        conn: ManagedConnection,
        code: str,
        detail: str,
        correlation_id: str | None,
    ) -> None:
        websocket_manager.enqueue_envelope(
            conn,
            build_error_envelope(
                code=code,
                detail=detail,
                correlation_id=correlation_id or conn.correlation_id,
            ),
        )

    async def handle_submit(self, conn: ManagedConnection, envelope: WSEnvelope) -> bool:
        if conn.identity is None:
            return False
        corr = envelope.correlation_id or conn.correlation_id

        try:
            payload = WSExamSubmitPayload.model_validate(envelope.payload)
        except ValidationError as exc:
            record_ws_drop("invalid_schema")
            record_ws_exam_event("exam.submit", outcome="rejected")
            self._send_error(
                conn,
                "INVALID_PAYLOAD",
                exc.errors()[0].get("msg", "Invalid exam.submit payload"),
                corr,
            )
            return False

        outcome = None
        domain_err: ExamDomainError | None = None
        async with _open_short_lived_db_session(conn.websocket) as db:
            if hasattr(db, "execute"):
                await db.execute(
                    text("SELECT set_config('app.current_institution_id', :inst_id, true)"),
                    {"inst_id": str(conn.identity.institution_id)},
                )
            try:
                outcome = await submit_exam_answer(
                    db,
                    institution_id=conn.identity.institution_id,
                    student_id=conn.identity.user_id,
                    exam_id=payload.exam_id,
                    question_id=payload.question_id,
                    selected_option_index=payload.selected_option_index,
                    client_submission_id=payload.client_submission_id,
                )
                if hasattr(db, "commit"):
                    await db.commit()
            except ExamDomainError as exc:
                domain_err = exc
                if hasattr(db, "commit"):
                    with contextlib.suppress(Exception):
                        await db.commit()

        if domain_err is not None:
            record_ws_exam_event("exam.submit", outcome=domain_err.code.lower())
            self._send_error(conn, domain_err.code, domain_err.detail, corr)
            return domain_err.code in {"EXAM_DEADLINE_EXPIRED", "EXAM_NOT_STARTED"}

        assert outcome is not None
        receipt = outcome.receipt
        record_ws_exam_event("exam.submit", outcome=receipt.status.lower())
        websocket_manager.enqueue_envelope(
            conn,
            build_exam_receipt_envelope(
                exam_id=str(receipt.exam_id),
                question_id=str(receipt.question_id),
                submission_id=str(receipt.submission_id) if receipt.submission_id else None,
                status=receipt.status,
                selected_option_index=receipt.selected_option_index,
                submitted_at=receipt.submitted_at.isoformat(),
                client_submission_id=receipt.client_submission_id,
                correlation_id=corr,
            ),
        )

        if receipt.status == "ACCEPTED":
            await websocket_manager.send_to_room(
                str(conn.identity.institution_id),
                normalize_room_id(outcome.class_section),
                build_exam_progress_envelope(
                    exam_id=str(receipt.exam_id),
                    question_id=str(receipt.question_id),
                    submission_count=outcome.submission_count,
                    participant_count=outcome.participant_count,
                    correlation_id=corr,
                ),
            )
        return True

    async def handle_sync(self, conn: ManagedConnection, envelope: WSEnvelope) -> bool:
        if conn.identity is None:
            return False
        corr = envelope.correlation_id or conn.correlation_id

        try:
            payload = WSExamSyncPayload.model_validate(envelope.payload)
        except ValidationError as exc:
            record_ws_drop("invalid_schema")
            record_ws_exam_event("exam.sync", outcome="rejected")
            self._send_error(
                conn,
                "INVALID_PAYLOAD",
                exc.errors()[0].get("msg", "Invalid exam.sync payload"),
                corr,
            )
            return False

        state: LiveExamStateRead | None = None
        domain_err: ExamDomainError | None = None
        async with _open_short_lived_db_session(conn.websocket) as db:
            if hasattr(db, "execute"):
                await db.execute(
                    text("SELECT set_config('app.current_institution_id', :inst_id, true)"),
                    {"inst_id": str(conn.identity.institution_id)},
                )
            try:
                state = await get_exam_state_snapshot(
                    db,
                    institution_id=conn.identity.institution_id,
                    user_id=conn.identity.user_id,
                    role=conn.identity.role,
                    exam_id=payload.exam_id,
                )
                if hasattr(db, "commit"):
                    await db.commit()
            except ExamDomainError as exc:
                domain_err = exc

        if domain_err is not None:
            record_ws_exam_event("exam.sync", outcome=domain_err.code.lower())
            self._send_error(conn, domain_err.code, domain_err.detail, corr)
            return False

        assert state is not None
        record_ws_exam_event("exam.sync", outcome="ok")
        websocket_manager.enqueue_envelope(
            conn,
            build_exam_state_envelope(
                state_payload=state.model_dump(mode="json"),
                correlation_id=corr,
            ),
        )
        return True

    async def broadcast_exam_started(
        self,
        *,
        institution_id: str,
        state: LiveExamStateRead,
        correlation_id: str | None = None,
    ) -> None:
        room_id = normalize_room_id(state.class_section)
        exam_id_str = str(state.id)
        await websocket_manager.send_to_room(
            institution_id,
            room_id,
            build_exam_started_envelope(
                exam_id=exam_id_str,
                title=state.title,
                subject=state.subject,
                class_section=state.class_section,
                duration_seconds=state.duration_seconds,
                started_at=state.started_at.isoformat() if state.started_at else None,
                ends_at=state.ends_at.isoformat() if state.ends_at else None,
                seconds_remaining=state.seconds_remaining,
                question_count=state.question_count,
                total_marks=state.total_marks,
                correlation_id=correlation_id,
            ),
        )
        record_ws_exam_event("exam.started", outcome="broadcast")

        for q in state.questions:
            await websocket_manager.send_to_room(
                institution_id,
                room_id,
                build_exam_question_envelope(
                    exam_id=exam_id_str,
                    question_id=str(q.id),
                    question_order=q.question_order,
                    prompt_text=q.prompt_text,
                    options=q.options,
                    marks=q.marks,
                    correlation_id=correlation_id,
                ),
            )
            record_ws_exam_event("exam.question", outcome="broadcast")

        if state.ends_at is not None:
            self._start_timer_task(
                institution_id=institution_id,
                exam_id=exam_id_str,
                class_section=state.class_section,
                ends_at=state.ends_at,
                correlation_id=correlation_id,
            )

    async def broadcast_exam_ended(
        self,
        *,
        institution_id: str,
        state: LiveExamStateRead,
        correlation_id: str | None = None,
    ) -> None:
        key = self._timer_key(institution_id, str(state.id))
        existing = self._timer_tasks.pop(key, None)
        if existing is not None and not existing.done() and existing is not asyncio.current_task():
            existing.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await existing

        room_id = normalize_room_id(state.class_section)
        await websocket_manager.send_to_room(
            institution_id,
            room_id,
            build_exam_ended_envelope(
                exam_id=str(state.id),
                class_section=state.class_section,
                ended_at=state.ended_at.isoformat() if state.ended_at else None,
                questions=[q.model_dump(mode="json") for q in state.questions],
                correlation_id=correlation_id,
            ),
        )
        record_ws_exam_event("exam.ended", outcome="broadcast")

    def _start_timer_task(
        self,
        *,
        institution_id: str,
        exam_id: str,
        class_section: str,
        ends_at: datetime,
        correlation_id: str | None = None,
    ) -> None:
        key = self._timer_key(institution_id, exam_id)
        prev = self._timer_tasks.pop(key, None)
        if prev is not None and not prev.done():
            prev.cancel()
        task = asyncio.create_task(
            self._run_countdown_loop(
                institution_id=institution_id,
                exam_id=exam_id,
                class_section=class_section,
                ends_at=ends_at,
                correlation_id=correlation_id,
            ),
            name=f"ws-exam-timer-{exam_id[:8]}",
        )
        self._timer_tasks[key] = task

        def _cleanup_done(done_task: asyncio.Task[None]) -> None:
            if self._timer_tasks.get(key) is done_task:
                self._timer_tasks.pop(key, None)

        task.add_done_callback(_cleanup_done)

    async def _should_emit_tick_redis(
        self,
        *,
        institution_id: str,
        exam_id: str,
        bucket: int,
        ttl_seconds: int,
    ) -> bool:
        redis_key = build_redis_key(institution_id, "ws_exam", f"tick:{exam_id}:{bucket}")
        try:
            async with redis_manager.client_context() as client:
                claimed = await client.set(redis_key, "1", nx=True, ex=max(2, ttl_seconds))
            return bool(claimed)
        except (RedisUnavailableError, RedisError, OSError):
            # Fail-soft: keep emitting local countdown ticks when Redis is offline
            return True

    async def _run_countdown_loop(
        self,
        *,
        institution_id: str,
        exam_id: str,
        class_section: str,
        ends_at: datetime,
        correlation_id: str | None = None,
    ) -> None:
        room_id = normalize_room_id(class_section)
        target_end = ends_at if ends_at.tzinfo else ends_at.replace(tzinfo=UTC)

        try:
            while not websocket_manager.is_draining:
                now = datetime.now(UTC)
                remaining = math.ceil((target_end - now).total_seconds())
                if remaining <= 0:
                    break

                step = _tick_interval_for_remaining(remaining)
                await asyncio.sleep(min(step, max(0.05, (target_end - now).total_seconds())))
                if websocket_manager.is_draining:
                    break

                now_after = datetime.now(UTC)
                rem_after = max(0, math.ceil((target_end - now_after).total_seconds()))
                if rem_after <= 0:
                    break

                if await self._should_emit_tick_redis(
                    institution_id=institution_id,
                    exam_id=exam_id,
                    bucket=rem_after,
                    ttl_seconds=10,
                ):
                    await websocket_manager.send_to_room(
                        institution_id,
                        room_id,
                        build_exam_tick_envelope(
                            exam_id=exam_id,
                            seconds_remaining=rem_after,
                            correlation_id=correlation_id,
                        ),
                    )
                    record_ws_exam_event("exam.tick", outcome="broadcast")

            if websocket_manager.is_draining:
                return

            # Deadline reached -> auto-close exam cleanly in PG & broadcast exam.ended
            try:
                inst_uuid = uuid.UUID(institution_id)
                exam_uuid = uuid.UUID(exam_id)
                async with AsyncSessionLocal() as db:
                    async with db.begin():
                        await db.execute(
                            text("SELECT set_config('app.current_institution_id', :inst_id, true)"),
                            {"inst_id": institution_id},
                        )
                        ended_state = await end_live_exam(
                            db,
                            institution_id=inst_uuid,
                            actor_id=None,
                            actor_role="teacher",
                            exam_id=exam_uuid,
                            skip_rbac=True,
                        )
                await self.broadcast_exam_ended(
                    institution_id=institution_id,
                    state=ended_state,
                    correlation_id=correlation_id,
                )
            except Exception as exc:
                logger.debug("Exam auto-close failed exam_id=%s: %s", exam_id, exc)
        except asyncio.CancelledError:
            raise

    async def shutdown(self) -> int:
        tasks = list(self._timer_tasks.values())
        self._timer_tasks.clear()
        for t in tasks:
            if not t.done():
                t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        return len(tasks)


ws_exam_coordinator = ExamRealtimeCoordinator()
