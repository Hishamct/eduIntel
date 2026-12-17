"""
backend/app/exams/schemas.py

Strict Pydantic schemas for Phase 9 Step 9.6 Live Examinations & Quizzes.
Enforces question option bounds and strips answer keys for students while `LIVE`.
"""

from __future__ import annotations

import datetime
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.realtime.schemas import normalize_class_section


class LiveExamQuestionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt_text: str = Field(min_length=3, max_length=2000)
    options: list[str] = Field(min_length=2, max_length=6)
    correct_option_index: int = Field(ge=0, le=5)
    marks: int = Field(default=1, ge=1, le=100)

    @field_validator("prompt_text")
    @classmethod
    def _clean_prompt(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 3:
            raise ValueError("Question prompt must contain at least 3 non-whitespace characters.")
        return cleaned

    @field_validator("options")
    @classmethod
    def _clean_options(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for opt in values:
            item = str(opt).strip()
            if not item or len(item) > 400:
                raise ValueError("Each option must be 1 to 400 non-whitespace characters.")
            cleaned.append(item)
        return cleaned

    @model_validator(mode="after")
    def _validate_correct_index(self) -> LiveExamQuestionCreate:
        if self.correct_option_index >= len(self.options):
            raise ValueError("correct_option_index must point to an existing option.")
        return self


class LiveExamCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=2, max_length=160)
    subject: str = Field(min_length=2, max_length=80)
    class_section: str = Field(min_length=1, max_length=32)
    duration_seconds: int = Field(default=300, ge=30, le=14400)
    questions: list[LiveExamQuestionCreate] = Field(min_length=1, max_length=100)

    @field_validator("title", "subject")
    @classmethod
    def _clean_text(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Field cannot be blank.")
        return cleaned

    @field_validator("class_section")
    @classmethod
    def _validate_section(cls, value: str) -> str:
        return normalize_class_section(value)


class ExamAnswerSubmitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question_id: uuid.UUID
    selected_option_index: int = Field(ge=0, le=5)
    client_submission_id: str | None = Field(default=None, max_length=64)

    @field_validator("client_submission_id")
    @classmethod
    def _clean_client_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class LiveExamQuestionPublicRead(BaseModel):
    id: uuid.UUID
    question_order: int
    prompt_text: str
    options: list[str]
    marks: int
    correct_option_index: int | None = None


class ExamSubmissionReceipt(BaseModel):
    submission_id: uuid.UUID | None = None
    exam_id: uuid.UUID
    question_id: uuid.UUID
    status: Literal["ACCEPTED", "IDEMPOTENT_REPLAY", "DUPLICATE_REJECTED"]
    selected_option_index: int
    submitted_at: datetime.datetime
    client_submission_id: str | None = None
    is_correct: bool | None = None
    awarded_marks: int | None = None


class LiveExamSummaryRead(BaseModel):
    id: uuid.UUID
    title: str
    subject: str
    class_section: str
    duration_seconds: int
    status: Literal["DRAFT", "LIVE", "ENDED"]
    started_at: datetime.datetime | None = None
    ends_at: datetime.datetime | None = None
    ended_at: datetime.datetime | None = None
    seconds_remaining: int = 0
    question_count: int = 0
    total_marks: int = 0
    created_at: datetime.datetime


class LiveExamStateRead(LiveExamSummaryRead):
    questions: list[LiveExamQuestionPublicRead] = Field(default_factory=list)
    my_submissions: list[ExamSubmissionReceipt] = Field(default_factory=list)
    earned_marks: int | None = None


class LiveExamStudentProgressRow(BaseModel):
    student_id: uuid.UUID
    answered_count: int
    earned_marks: int
    correct_count: int


class LiveExamMonitorRead(LiveExamSummaryRead):
    total_submissions: int = 0
    participant_count: int = 0
    students: list[LiveExamStudentProgressRow] = Field(default_factory=list)
