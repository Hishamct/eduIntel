"""
backend/app/exams/service.py

Server-authoritative business logic for Phase 9 Step 9.6 Live Examinations & Quizzes:
- Enforces role & class-section authorization (`Timetable` for teachers, `StudentProfile` for students).
- Computes deadlines strictly from PostgreSQL `clock_timestamp()`.
- Strips `correct_option_index` and grading verdicts for students until `status == 'ENDED'`.
- Enforces single submission per `(exam_id, question_id, student_id)` atomically via
  `INSERT ... ON CONFLICT DO NOTHING` and idempotent `client_submission_id` replay detection.
"""

from __future__ import annotations

import datetime
import uuid
from dataclasses import dataclass

from fastapi import HTTPException, status
from sqlalchemy import case, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.admin.models import Timetable
from app.exams.models import LiveExam, LiveExamQuestion, LiveExamSubmission
from app.exams.schemas import (
    ExamSubmissionReceipt,
    LiveExamCreate,
    LiveExamMonitorRead,
    LiveExamQuestionPublicRead,
    LiveExamStateRead,
    LiveExamStudentProgressRow,
    LiveExamSummaryRead,
)
from app.users.models import StudentProfile


class ExamDomainError(Exception):
    """Structured domain failure shared by HTTP routes and WebSocket handlers."""

    def __init__(self, code: str, detail: str, *, http_status: int = 400) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.http_status = http_status


@dataclass(frozen=True)
class SubmissionOutcome:
    receipt: ExamSubmissionReceipt
    class_section: str
    submission_count: int
    participant_count: int


async def _db_clock(db: AsyncSession) -> datetime.datetime:
    now_val = (await db.execute(select(func.clock_timestamp()))).scalar_one()
    if now_val.tzinfo is None:
        return now_val.replace(tzinfo=datetime.UTC)
    return now_val


async def _assert_teacher_or_admin_section(
    db: AsyncSession,
    *,
    institution_id: uuid.UUID,
    user_id: uuid.UUID,
    role: str,
    class_section: str,
) -> None:
    if role in {"admin", "platform_admin"}:
        return
    if role != "teacher":
        raise ExamDomainError(
            "FORBIDDEN_ROLE",
            "Only assigned teachers or administrators can manage live exams.",
            http_status=status.HTTP_403_FORBIDDEN,
        )
    assigned = (
        await db.execute(
            select(Timetable.id)
            .where(
                Timetable.institution_id == institution_id,
                Timetable.teacher_id == user_id,
                func.lower(Timetable.class_section) == class_section.strip().lower(),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if assigned is None:
        raise ExamDomainError(
            "FORBIDDEN_CLASSROOM",
            f"Teacher is not assigned to classroom '{class_section}'.",
            http_status=status.HTTP_403_FORBIDDEN,
        )


async def _resolve_student_section(
    db: AsyncSession,
    *,
    institution_id: uuid.UUID,
    user_id: uuid.UUID,
) -> str | None:
    profile = (
        await db.execute(
            select(StudentProfile).where(
                StudentProfile.institution_id == institution_id,
                StudentProfile.user_id == user_id,
            )
        )
    ).scalar_one_or_none()
    if profile is None or not profile.grade or not profile.section:
        return None
    return f"{profile.grade}-{profile.section}".strip()


async def _assert_exam_read_access(
    db: AsyncSession,
    *,
    institution_id: uuid.UUID,
    user_id: uuid.UUID,
    role: str,
    exam: LiveExam,
) -> None:
    if role in {"admin", "platform_admin"}:
        return
    if role == "teacher":
        if exam.created_by == user_id:
            return
        await _assert_teacher_or_admin_section(
            db,
            institution_id=institution_id,
            user_id=user_id,
            role=role,
            class_section=exam.class_section,
        )
        return
    if role == "student":
        if exam.status == "DRAFT":
            raise ExamDomainError(
                "EXAM_NOT_AVAILABLE",
                "Exam has not been started yet.",
                http_status=status.HTTP_403_FORBIDDEN,
            )
        student_section = await _resolve_student_section(
            db, institution_id=institution_id, user_id=user_id
        )
        if not student_section or student_section.lower() != exam.class_section.strip().lower():
            raise ExamDomainError(
                "FORBIDDEN_CLASSROOM",
                "Student is not enrolled in this exam's class section.",
                http_status=status.HTTP_403_FORBIDDEN,
            )
        return
    raise ExamDomainError("FORBIDDEN_ROLE", "Unsupported role.", http_status=status.HTTP_403_FORBIDDEN)


async def close_expired_exams_for_tenant(db: AsyncSession, institution_id: uuid.UUID) -> int:
    stmt = (
        update(LiveExam)
        .where(
            LiveExam.institution_id == institution_id,
            LiveExam.status == "LIVE",
            LiveExam.ends_at.is_not(None),
            LiveExam.ends_at <= func.clock_timestamp(),
        )
        .values(
            status="ENDED",
            ended_at=LiveExam.ends_at,
            updated_at=func.clock_timestamp(),
        )
    )
    res = await db.execute(stmt)
    return int(res.rowcount or 0)


async def _close_single_if_expired(
    db: AsyncSession,
    exam: LiveExam,
    now: datetime.datetime,
) -> bool:
    if exam.status != "LIVE" or exam.ends_at is None:
        return False
    ends_at = exam.ends_at if exam.ends_at.tzinfo else exam.ends_at.replace(tzinfo=datetime.UTC)
    if ends_at > now:
        return False
    await db.execute(
        update(LiveExam)
        .where(
            LiveExam.id == exam.id,
            LiveExam.institution_id == exam.institution_id,
            LiveExam.status == "LIVE",
        )
        .values(status="ENDED", ended_at=ends_at, updated_at=func.clock_timestamp())
    )
    exam.status = "ENDED"
    exam.ended_at = ends_at
    return True


def _compute_seconds_remaining(exam: LiveExam, now: datetime.datetime) -> int:
    if exam.status != "LIVE" or exam.ends_at is None:
        return 0
    ends_at = exam.ends_at if exam.ends_at.tzinfo else exam.ends_at.replace(tzinfo=datetime.UTC)
    return max(0, int((ends_at - now).total_seconds()))


def _serialize_question(
    q: LiveExamQuestion,
    *,
    reveal_answer: bool,
) -> LiveExamQuestionPublicRead:
    return LiveExamQuestionPublicRead(
        id=q.id,
        question_order=q.question_order,
        prompt_text=q.prompt_text,
        options=list(q.options_json or []),
        marks=q.marks,
        correct_option_index=q.correct_option_index if reveal_answer else None,
    )


def _serialize_receipt(
    sub: LiveExamSubmission,
    *,
    status_label: str,
    reveal_grading: bool,
) -> ExamSubmissionReceipt:
    return ExamSubmissionReceipt(
        submission_id=sub.id,
        exam_id=sub.exam_id,
        question_id=sub.question_id,
        status=status_label,  # type: ignore[arg-type]
        selected_option_index=sub.selected_option_index,
        submitted_at=sub.submitted_at,
        client_submission_id=sub.client_submission_id,
        is_correct=sub.is_correct if reveal_grading else None,
        awarded_marks=sub.awarded_marks if reveal_grading else None,
    )


async def create_live_exam(
    db: AsyncSession,
    *,
    institution_id: uuid.UUID,
    creator_id: uuid.UUID,
    creator_role: str,
    payload: LiveExamCreate,
) -> LiveExamStateRead:
    await _assert_teacher_or_admin_section(
        db,
        institution_id=institution_id,
        user_id=creator_id,
        role=creator_role,
        class_section=payload.class_section,
    )

    exam = LiveExam(
        id=uuid.uuid4(),
        institution_id=institution_id,
        created_by=creator_id,
        title=payload.title,
        subject=payload.subject,
        class_section=payload.class_section,
        duration_seconds=payload.duration_seconds,
        status="DRAFT",
    )
    db.add(exam)
    await db.flush()

    questions: list[LiveExamQuestion] = []
    for idx, q in enumerate(payload.questions, start=1):
        row = LiveExamQuestion(
            id=uuid.uuid4(),
            institution_id=institution_id,
            exam_id=exam.id,
            question_order=idx,
            prompt_text=q.prompt_text,
            options_json=q.options,
            correct_option_index=q.correct_option_index,
            marks=q.marks,
        )
        db.add(row)
        questions.append(row)
    await db.flush()
    await db.refresh(exam)

    return LiveExamStateRead(
        id=exam.id,
        title=exam.title,
        subject=exam.subject,
        class_section=exam.class_section,
        duration_seconds=exam.duration_seconds,
        status="DRAFT",
        started_at=exam.started_at,
        ends_at=exam.ends_at,
        ended_at=exam.ended_at,
        seconds_remaining=0,
        question_count=len(questions),
        total_marks=sum(q.marks for q in questions),
        created_at=exam.created_at,
        questions=[_serialize_question(q, reveal_answer=True) for q in questions],
        my_submissions=[],
        earned_marks=None,
    )


async def list_live_exams(
    db: AsyncSession,
    *,
    institution_id: uuid.UUID,
    user_id: uuid.UUID,
    role: str,
) -> list[LiveExamSummaryRead]:
    await close_expired_exams_for_tenant(db, institution_id)
    now = await _db_clock(db)

    stmt = (
        select(LiveExam)
        .options(selectinload(LiveExam.questions))
        .where(LiveExam.institution_id == institution_id)
        .order_by(LiveExam.created_at.desc())
    )

    if role == "student":
        section = await _resolve_student_section(db, institution_id=institution_id, user_id=user_id)
        if not section:
            return []
        stmt = stmt.where(
            func.lower(LiveExam.class_section) == section.lower(),
            LiveExam.status.in_(("LIVE", "ENDED")),
        )
    elif role == "teacher":
        assigned_sections = (
            select(func.lower(Timetable.class_section))
            .where(
                Timetable.institution_id == institution_id,
                Timetable.teacher_id == user_id,
            )
            .scalar_subquery()
        )
        stmt = stmt.where(
            (LiveExam.created_by == user_id)
            | func.lower(LiveExam.class_section).in_(assigned_sections)
        )

    exams = (await db.execute(stmt)).scalars().all()
    summaries: list[LiveExamSummaryRead] = []
    for ex in exams:
        qs = list(ex.questions or [])
        summaries.append(
            LiveExamSummaryRead(
                id=ex.id,
                title=ex.title,
                subject=ex.subject,
                class_section=ex.class_section,
                duration_seconds=ex.duration_seconds,
                status=ex.status,  # type: ignore[arg-type]
                started_at=ex.started_at,
                ends_at=ex.ends_at,
                ended_at=ex.ended_at,
                seconds_remaining=_compute_seconds_remaining(ex, now),
                question_count=len(qs),
                total_marks=sum(q.marks for q in qs),
                created_at=ex.created_at,
            )
        )
    return summaries


async def get_exam_state_snapshot(
    db: AsyncSession,
    *,
    institution_id: uuid.UUID,
    user_id: uuid.UUID,
    role: str,
    exam_id: uuid.UUID,
) -> LiveExamStateRead:
    exam = (
        await db.execute(
            select(LiveExam)
            .options(selectinload(LiveExam.questions))
            .where(LiveExam.id == exam_id, LiveExam.institution_id == institution_id)
        )
    ).scalar_one_or_none()
    if exam is None:
        raise ExamDomainError(
            "EXAM_NOT_FOUND",
            "Live exam not found.",
            http_status=status.HTTP_404_NOT_FOUND,
        )

    await _assert_exam_read_access(
        db, institution_id=institution_id, user_id=user_id, role=role, exam=exam
    )
    now = await _db_clock(db)
    await _close_single_if_expired(db, exam, now)

    reveal_answer = role != "student" or exam.status == "ENDED"
    reveal_grading = role != "student" or exam.status == "ENDED"
    questions = sorted(exam.questions or [], key=lambda item: item.question_order)

    my_submissions: list[ExamSubmissionReceipt] = []
    earned_marks: int | None = None
    if role == "student":
        sub_rows = (
            await db.execute(
                select(LiveExamSubmission)
                .where(
                    LiveExamSubmission.institution_id == institution_id,
                    LiveExamSubmission.exam_id == exam_id,
                    LiveExamSubmission.student_id == user_id,
                )
                .order_by(LiveExamSubmission.submitted_at.asc())
            )
        ).scalars().all()
        my_submissions = [
            _serialize_receipt(s, status_label="ACCEPTED", reveal_grading=reveal_grading)
            for s in sub_rows
        ]
        if reveal_grading:
            earned_marks = sum(int(s.awarded_marks) for s in sub_rows)

    return LiveExamStateRead(
        id=exam.id,
        title=exam.title,
        subject=exam.subject,
        class_section=exam.class_section,
        duration_seconds=exam.duration_seconds,
        status=exam.status,  # type: ignore[arg-type]
        started_at=exam.started_at,
        ends_at=exam.ends_at,
        ended_at=exam.ended_at,
        seconds_remaining=_compute_seconds_remaining(exam, now),
        question_count=len(questions),
        total_marks=sum(q.marks for q in questions),
        created_at=exam.created_at,
        questions=[_serialize_question(q, reveal_answer=reveal_answer) for q in questions],
        my_submissions=my_submissions,
        earned_marks=earned_marks,
    )


async def start_live_exam(
    db: AsyncSession,
    *,
    institution_id: uuid.UUID,
    actor_id: uuid.UUID,
    actor_role: str,
    exam_id: uuid.UUID,
) -> LiveExamStateRead:
    exam = (
        await db.execute(
            select(LiveExam)
            .options(selectinload(LiveExam.questions))
            .where(LiveExam.id == exam_id, LiveExam.institution_id == institution_id)
        )
    ).scalar_one_or_none()
    if exam is None:
        raise ExamDomainError(
            "EXAM_NOT_FOUND",
            "Live exam not found.",
            http_status=status.HTTP_404_NOT_FOUND,
        )

    await _assert_teacher_or_admin_section(
        db,
        institution_id=institution_id,
        user_id=actor_id,
        role=actor_role,
        class_section=exam.class_section,
    )

    row = (
        await db.execute(
            text(
                """
                UPDATE public.live_exams
                SET status = 'LIVE',
                    started_at = clock_timestamp(),
                    ends_at = clock_timestamp() + make_interval(secs => duration_seconds),
                    updated_at = clock_timestamp()
                WHERE id = :exam_id
                  AND institution_id = :inst_id
                  AND status = 'DRAFT'
                RETURNING started_at, ends_at
                """
            ),
            {"exam_id": exam_id, "inst_id": institution_id},
        )
    ).fetchone()
    if row is None:
        raise ExamDomainError(
            "EXAM_ALREADY_STARTED",
            "Exam cannot be started because it is already live or ended.",
            http_status=status.HTTP_409_CONFLICT,
        )

    exam.status = "LIVE"
    exam.started_at = row.started_at
    exam.ends_at = row.ends_at
    now = await _db_clock(db)
    questions = sorted(exam.questions or [], key=lambda item: item.question_order)

    return LiveExamStateRead(
        id=exam.id,
        title=exam.title,
        subject=exam.subject,
        class_section=exam.class_section,
        duration_seconds=exam.duration_seconds,
        status="LIVE",
        started_at=exam.started_at,
        ends_at=exam.ends_at,
        ended_at=None,
        seconds_remaining=_compute_seconds_remaining(exam, now),
        question_count=len(questions),
        total_marks=sum(q.marks for q in questions),
        created_at=exam.created_at,
        questions=[_serialize_question(q, reveal_answer=False) for q in questions],
        my_submissions=[],
        earned_marks=None,
    )


async def end_live_exam(
    db: AsyncSession,
    *,
    institution_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    actor_role: str,
    exam_id: uuid.UUID,
    skip_rbac: bool = False,
) -> LiveExamStateRead:
    exam = (
        await db.execute(
            select(LiveExam)
            .options(selectinload(LiveExam.questions))
            .where(LiveExam.id == exam_id, LiveExam.institution_id == institution_id)
        )
    ).scalar_one_or_none()
    if exam is None:
        raise ExamDomainError(
            "EXAM_NOT_FOUND",
            "Live exam not found.",
            http_status=status.HTTP_404_NOT_FOUND,
        )

    if not skip_rbac and actor_id is not None:
        await _assert_teacher_or_admin_section(
            db,
            institution_id=institution_id,
            user_id=actor_id,
            role=actor_role,
            class_section=exam.class_section,
        )

    if exam.status == "DRAFT":
        raise ExamDomainError(
            "EXAM_NOT_STARTED",
            "Draft exams must be started before they can be ended.",
            http_status=status.HTTP_409_CONFLICT,
        )

    if exam.status == "LIVE":
        row = (
            await db.execute(
                text(
                    """
                    UPDATE public.live_exams
                    SET status = 'ENDED',
                        ended_at = COALESCE(
                            LEAST(ends_at, clock_timestamp()),
                            clock_timestamp()
                        ),
                        updated_at = clock_timestamp()
                    WHERE id = :exam_id
                      AND institution_id = :inst_id
                      AND status = 'LIVE'
                    RETURNING ended_at
                    """
                ),
                {"exam_id": exam_id, "inst_id": institution_id},
            )
        ).fetchone()
        exam.status = "ENDED"
        if row is not None:
            exam.ended_at = row.ended_at

    questions = sorted(exam.questions or [], key=lambda item: item.question_order)
    return LiveExamStateRead(
        id=exam.id,
        title=exam.title,
        subject=exam.subject,
        class_section=exam.class_section,
        duration_seconds=exam.duration_seconds,
        status="ENDED",
        started_at=exam.started_at,
        ends_at=exam.ends_at,
        ended_at=exam.ended_at,
        seconds_remaining=0,
        question_count=len(questions),
        total_marks=sum(q.marks for q in questions),
        created_at=exam.created_at,
        questions=[_serialize_question(q, reveal_answer=True) for q in questions],
        my_submissions=[],
        earned_marks=None,
    )


async def submit_exam_answer(
    db: AsyncSession,
    *,
    institution_id: uuid.UUID,
    student_id: uuid.UUID,
    exam_id: uuid.UUID,
    question_id: uuid.UUID,
    selected_option_index: int,
    client_submission_id: str | None = None,
) -> SubmissionOutcome:
    exam = (
        await db.execute(
            select(LiveExam).where(
                LiveExam.id == exam_id,
                LiveExam.institution_id == institution_id,
            )
        )
    ).scalar_one_or_none()
    if exam is None:
        raise ExamDomainError(
            "EXAM_NOT_FOUND",
            "Live exam not found.",
            http_status=status.HTTP_404_NOT_FOUND,
        )

    student_section = await _resolve_student_section(
        db, institution_id=institution_id, user_id=student_id
    )
    if not student_section or student_section.lower() != exam.class_section.strip().lower():
        raise ExamDomainError(
            "FORBIDDEN_CLASSROOM",
            "Student is not enrolled in this exam's class section.",
            http_status=status.HTTP_403_FORBIDDEN,
        )

    now = await _db_clock(db)
    await _close_single_if_expired(db, exam, now)
    if exam.status == "DRAFT":
        raise ExamDomainError(
            "EXAM_NOT_STARTED",
            "Exam has not started yet.",
            http_status=status.HTTP_409_CONFLICT,
        )
    if exam.status == "ENDED":
        raise ExamDomainError(
            "EXAM_DEADLINE_EXPIRED",
            "Exam submission deadline has passed.",
            http_status=status.HTTP_409_CONFLICT,
        )

    question = (
        await db.execute(
            select(LiveExamQuestion).where(
                LiveExamQuestion.id == question_id,
                LiveExamQuestion.exam_id == exam_id,
                LiveExamQuestion.institution_id == institution_id,
            )
        )
    ).scalar_one_or_none()
    if question is None:
        raise ExamDomainError(
            "QUESTION_NOT_FOUND",
            "Exam question not found.",
            http_status=status.HTTP_404_NOT_FOUND,
        )

    options = list(question.options_json or [])
    if selected_option_index < 0 or selected_option_index >= len(options):
        raise ExamDomainError(
            "INVALID_OPTION",
            f"selected_option_index must be between 0 and {max(0, len(options) - 1)}.",
            http_status=status.HTTP_422_UNPROCESSABLE_ENTITY,
        )

    is_correct = selected_option_index == question.correct_option_index
    awarded_marks = int(question.marks) if is_correct else 0

    insert_stmt = (
        pg_insert(LiveExamSubmission)
        .values(
            id=uuid.uuid4(),
            institution_id=institution_id,
            exam_id=exam_id,
            question_id=question_id,
            student_id=student_id,
            selected_option_index=selected_option_index,
            is_correct=is_correct,
            awarded_marks=awarded_marks,
            client_submission_id=client_submission_id,
        )
        .on_conflict_do_nothing()
        .returning(LiveExamSubmission.id, LiveExamSubmission.submitted_at)
    )
    inserted_row = (await db.execute(insert_stmt)).fetchone()

    if inserted_row is not None:
        status_label = "ACCEPTED"
        receipt = ExamSubmissionReceipt(
            submission_id=inserted_row.id,
            exam_id=exam_id,
            question_id=question_id,
            status="ACCEPTED",
            selected_option_index=selected_option_index,
            submitted_at=inserted_row.submitted_at,
            client_submission_id=client_submission_id,
        )
    else:
        existing = (
            await db.execute(
                select(LiveExamSubmission).where(
                    LiveExamSubmission.institution_id == institution_id,
                    LiveExamSubmission.exam_id == exam_id,
                    LiveExamSubmission.question_id == question_id,
                    LiveExamSubmission.student_id == student_id,
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            # Collision occurred via client_submission_id reuse across a different question
            raise ExamDomainError(
                "DUPLICATE_CLIENT_SUBMISSION_ID",
                "client_submission_id was already used on another submission.",
                http_status=status.HTTP_409_CONFLICT,
            )

        is_replay = (
            client_submission_id is not None
            and existing.client_submission_id == client_submission_id
            and existing.selected_option_index == selected_option_index
        )
        status_label = "IDEMPOTENT_REPLAY" if is_replay else "DUPLICATE_REJECTED"
        receipt = _serialize_receipt(
            existing,
            status_label=status_label,
            reveal_grading=False,
        )

    counts = (
        await db.execute(
            select(
                func.count(LiveExamSubmission.id),
                func.count(func.distinct(LiveExamSubmission.student_id)),
            ).where(
                LiveExamSubmission.institution_id == institution_id,
                LiveExamSubmission.exam_id == exam_id,
            )
        )
    ).one()

    return SubmissionOutcome(
        receipt=receipt,
        class_section=exam.class_section,
        submission_count=int(counts[0] or 0),
        participant_count=int(counts[1] or 0),
    )


async def get_exam_monitor_summary(
    db: AsyncSession,
    *,
    institution_id: uuid.UUID,
    actor_id: uuid.UUID,
    actor_role: str,
    exam_id: uuid.UUID,
) -> LiveExamMonitorRead:
    exam = (
        await db.execute(
            select(LiveExam)
            .options(selectinload(LiveExam.questions))
            .where(LiveExam.id == exam_id, LiveExam.institution_id == institution_id)
        )
    ).scalar_one_or_none()
    if exam is None:
        raise ExamDomainError(
            "EXAM_NOT_FOUND",
            "Live exam not found.",
            http_status=status.HTTP_404_NOT_FOUND,
        )

    await _assert_teacher_or_admin_section(
        db,
        institution_id=institution_id,
        user_id=actor_id,
        role=actor_role,
        class_section=exam.class_section,
    )
    now = await _db_clock(db)
    await _close_single_if_expired(db, exam, now)

    rows = (
        await db.execute(
            select(
                LiveExamSubmission.student_id,
                func.count(LiveExamSubmission.id).label("answered_count"),
                func.coalesce(func.sum(LiveExamSubmission.awarded_marks), 0).label("earned_marks"),
                func.coalesce(
                    func.sum(case((LiveExamSubmission.is_correct.is_(True), 1), else_=0)),
                    0,
                ).label("correct_count"),
            )
            .where(
                LiveExamSubmission.institution_id == institution_id,
                LiveExamSubmission.exam_id == exam_id,
            )
            .group_by(LiveExamSubmission.student_id)
            .order_by(LiveExamSubmission.student_id.asc())
        )
    ).all()

    qs = list(exam.questions or [])
    students = [
        LiveExamStudentProgressRow(
            student_id=row.student_id,
            answered_count=int(row.answered_count or 0),
            earned_marks=int(row.earned_marks or 0),
            correct_count=int(row.correct_count or 0),
        )
        for row in rows
    ]
    return LiveExamMonitorRead(
        id=exam.id,
        title=exam.title,
        subject=exam.subject,
        class_section=exam.class_section,
        duration_seconds=exam.duration_seconds,
        status=exam.status,  # type: ignore[arg-type]
        started_at=exam.started_at,
        ends_at=exam.ends_at,
        ended_at=exam.ended_at,
        seconds_remaining=_compute_seconds_remaining(exam, now),
        question_count=len(qs),
        total_marks=sum(q.marks for q in qs),
        created_at=exam.created_at,
        total_submissions=sum(s.answered_count for s in students),
        participant_count=len(students),
        students=students,
    )


def raise_http_for_domain_error(exc: ExamDomainError) -> None:
    raise HTTPException(
        status_code=exc.http_status,
        detail={"code": exc.code, "message": exc.detail},
    ) from exc
