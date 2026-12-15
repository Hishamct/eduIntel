"""
backend/app/exams/models.py

Multi-tenant PostgreSQL models for Phase 9 Step 9.6 Live Examinations & Quizzes:
- `LiveExam`: server-authoritative timing (`started_at`, `ends_at`) & status state machine.
- `LiveExamQuestion`: ordered quiz items with server-only `correct_option_index`.
- `LiveExamSubmission`: immutable per-student, per-question answers enforced by DB uniqueness.
"""

from __future__ import annotations

import datetime
import uuid

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.core.models import TimestampMixin


class LiveExam(Base, TimestampMixin):
    __tablename__ = "live_exams"
    __table_args__ = (
        CheckConstraint(
            "duration_seconds BETWEEN 30 AND 14400",
            name="ck_live_exams_duration_bounds",
        ),
        CheckConstraint(
            "status IN ('DRAFT', 'LIVE', 'ENDED')",
            name="ck_live_exams_status",
        ),
        CheckConstraint(
            "started_at IS NULL OR ends_at IS NULL OR ends_at > started_at",
            name="ck_live_exams_window_order",
        ),
        Index("ix_live_exams_inst_section_status", "institution_id", "class_section", "status"),
        Index("ix_live_exams_inst_created", "institution_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    institution_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("institutions.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    created_by: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    subject: Mapped[str] = mapped_column(String(80), nullable=False)
    class_section: Mapped[str] = mapped_column(String(32), nullable=False)
    duration_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=text("'DRAFT'"), default="DRAFT"
    )
    started_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    ends_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    ended_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    questions: Mapped[list[LiveExamQuestion]] = relationship(
        back_populates="exam",
        order_by="LiveExamQuestion.question_order",
        cascade="all, delete-orphan",
    )


class LiveExamQuestion(Base, TimestampMixin):
    __tablename__ = "live_exam_questions"
    __table_args__ = (
        UniqueConstraint("exam_id", "question_order", name="uq_live_exam_question_order"),
        CheckConstraint("question_order >= 1", name="ck_live_exam_questions_order_pos"),
        CheckConstraint(
            "correct_option_index >= 0",
            name="ck_live_exam_questions_correct_idx_nonneg",
        ),
        CheckConstraint("marks >= 1", name="ck_live_exam_questions_marks_pos"),
        Index("ix_live_exam_questions_inst_exam", "institution_id", "exam_id", "question_order"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    institution_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("institutions.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    exam_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("live_exams.id", ondelete="CASCADE"), nullable=False, index=True
    )
    question_order: Mapped[int] = mapped_column(Integer, nullable=False)
    prompt_text: Mapped[str] = mapped_column(Text, nullable=False)
    options_json: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    correct_option_index: Mapped[int] = mapped_column(Integer, nullable=False)
    marks: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"), default=1)

    exam: Mapped[LiveExam] = relationship(back_populates="questions")


class LiveExamSubmission(Base, TimestampMixin):
    __tablename__ = "live_exam_submissions"
    __table_args__ = (
        UniqueConstraint(
            "exam_id",
            "question_id",
            "student_id",
            name="uq_live_exam_submission_unique",
        ),
        CheckConstraint(
            "selected_option_index >= 0",
            name="ck_live_exam_submissions_selected_nonneg",
        ),
        CheckConstraint(
            "awarded_marks >= 0",
            name="ck_live_exam_submissions_marks_nonneg",
        ),
        Index(
            "ix_live_exam_submissions_inst_exam_student",
            "institution_id",
            "exam_id",
            "student_id",
        ),
        Index(
            "ix_live_exam_submissions_client_idem",
            "institution_id",
            "student_id",
            "client_submission_id",
            unique=True,
            postgresql_where=text("client_submission_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    institution_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("institutions.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    exam_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("live_exams.id", ondelete="CASCADE"), nullable=False, index=True
    )
    question_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("live_exam_questions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    student_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    selected_option_index: Mapped[int] = mapped_column(Integer, nullable=False)
    is_correct: Mapped[bool] = mapped_column(Boolean, nullable=False)
    awarded_marks: Mapped[int] = mapped_column(Integer, nullable=False)
    client_submission_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    submitted_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.clock_timestamp()
    )
