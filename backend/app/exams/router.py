"""
backend/app/exams/router.py

Authenticated Multi-Tenant REST APIs for Phase 9 Step 9.6 Live Examinations & Quizzes:
- Teachers & Admins create, launch, monitor, and end live exams.
- Students list/sync enrolled exams and submit answers via HTTP fallback.
"""

from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tenant import TenantContext, get_tenant_db, require_tenant_role
from app.exams import service
from app.exams.schemas import (
    ExamAnswerSubmitRequest,
    ExamSubmissionReceipt,
    LiveExamCreate,
    LiveExamMonitorRead,
    LiveExamStateRead,
    LiveExamSummaryRead,
)
from app.exams.service import ExamDomainError, raise_http_for_domain_error
from app.observability.metrics import record_ws_exam_event
from app.realtime.classroom import normalize_room_id
from app.realtime.exams import ws_exam_coordinator
from app.realtime.manager import websocket_manager
from app.realtime.schemas import build_exam_progress_envelope
from app.users.dependencies import require_role
from app.users.models import User

logger = logging.getLogger("app.exams.router")
router = APIRouter(prefix="/exams", tags=["exams"])


async def _push_started_after_commit(institution_id: str, state: LiveExamStateRead) -> None:
    try:
        await ws_exam_coordinator.broadcast_exam_started(
            institution_id=institution_id,
            state=state,
        )
    except Exception as exc:
        logger.debug("Fail-soft skipped WS exam.started broadcast: %s", exc)


async def _push_ended_after_commit(institution_id: str, state: LiveExamStateRead) -> None:
    try:
        await ws_exam_coordinator.broadcast_exam_ended(
            institution_id=institution_id,
            state=state,
        )
    except Exception as exc:
        logger.debug("Fail-soft skipped WS exam.ended broadcast: %s", exc)


async def _push_http_submission_progress(
    institution_id: str,
    class_section: str,
    exam_id: str,
    question_id: str,
    submission_count: int,
    participant_count: int,
) -> None:
    try:
        await websocket_manager.send_to_room(
            institution_id,
            normalize_room_id(class_section),
            build_exam_progress_envelope(
                exam_id=exam_id,
                question_id=question_id,
                submission_count=submission_count,
                participant_count=participant_count,
            ),
        )
    except Exception as exc:
        logger.debug("Fail-soft skipped HTTP exam.progress push: %s", exc)


@router.post("/", response_model=LiveExamStateRead, status_code=status.HTTP_201_CREATED)
async def create_exam(
    payload: LiveExamCreate,
    current_user: User = Depends(require_role("teacher", "admin")),
    tenant: TenantContext = Depends(require_tenant_role("teacher", "admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    try:
        return await service.create_live_exam(
            db,
            institution_id=tenant.institution_id,
            creator_id=current_user.id,
            creator_role=tenant.role,
            payload=payload,
        )
    except ExamDomainError as exc:
        raise_http_for_domain_error(exc)


@router.get("/", response_model=list[LiveExamSummaryRead])
async def list_exams(
    current_user: User = Depends(require_role("student", "teacher", "admin")),
    tenant: TenantContext = Depends(require_tenant_role("student", "teacher", "admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    return await service.list_live_exams(
        db,
        institution_id=tenant.institution_id,
        user_id=current_user.id,
        role=tenant.role,
    )


@router.get("/{exam_id}", response_model=LiveExamStateRead)
async def get_exam_detail(
    exam_id: uuid.UUID,
    current_user: User = Depends(require_role("student", "teacher", "admin")),
    tenant: TenantContext = Depends(require_tenant_role("student", "teacher", "admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    try:
        return await service.get_exam_state_snapshot(
            db,
            institution_id=tenant.institution_id,
            user_id=current_user.id,
            role=tenant.role,
            exam_id=exam_id,
        )
    except ExamDomainError as exc:
        raise_http_for_domain_error(exc)


@router.get("/{exam_id}/monitor", response_model=LiveExamMonitorRead)
async def monitor_exam(
    exam_id: uuid.UUID,
    current_user: User = Depends(require_role("teacher", "admin")),
    tenant: TenantContext = Depends(require_tenant_role("teacher", "admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    try:
        return await service.get_exam_monitor_summary(
            db,
            institution_id=tenant.institution_id,
            actor_id=current_user.id,
            actor_role=tenant.role,
            exam_id=exam_id,
        )
    except ExamDomainError as exc:
        raise_http_for_domain_error(exc)


@router.post("/{exam_id}/start", response_model=LiveExamStateRead)
async def start_exam(
    exam_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_role("teacher", "admin")),
    tenant: TenantContext = Depends(require_tenant_role("teacher", "admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    try:
        state = await service.start_live_exam(
            db,
            institution_id=tenant.institution_id,
            actor_id=current_user.id,
            actor_role=tenant.role,
            exam_id=exam_id,
        )
    except ExamDomainError as exc:
        raise_http_for_domain_error(exc)

    background_tasks.add_task(_push_started_after_commit, str(tenant.institution_id), state)
    return state


@router.post("/{exam_id}/end", response_model=LiveExamStateRead)
async def end_exam(
    exam_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_role("teacher", "admin")),
    tenant: TenantContext = Depends(require_tenant_role("teacher", "admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    try:
        state = await service.end_live_exam(
            db,
            institution_id=tenant.institution_id,
            actor_id=current_user.id,
            actor_role=tenant.role,
            exam_id=exam_id,
        )
    except ExamDomainError as exc:
        raise_http_for_domain_error(exc)

    background_tasks.add_task(_push_ended_after_commit, str(tenant.institution_id), state)
    return state


@router.post("/{exam_id}/submit", response_model=ExamSubmissionReceipt)
async def submit_exam_answer_http(
    exam_id: uuid.UUID,
    payload: ExamAnswerSubmitRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_role("student")),
    tenant: TenantContext = Depends(require_tenant_role("student")),
    db: AsyncSession = Depends(get_tenant_db),
):
    try:
        outcome = await service.submit_exam_answer(
            db,
            institution_id=tenant.institution_id,
            student_id=current_user.id,
            exam_id=exam_id,
            question_id=payload.question_id,
            selected_option_index=payload.selected_option_index,
            client_submission_id=payload.client_submission_id,
        )
    except ExamDomainError as exc:
        record_ws_exam_event("exam.submit", outcome=exc.code.lower())
        raise_http_for_domain_error(exc)

    record_ws_exam_event("exam.submit", outcome=outcome.receipt.status.lower())
    if outcome.receipt.status == "ACCEPTED":
        background_tasks.add_task(
            _push_http_submission_progress,
            str(tenant.institution_id),
            outcome.class_section,
            str(exam_id),
            str(payload.question_id),
            outcome.submission_count,
            outcome.participant_count,
        )
    return outcome.receipt
