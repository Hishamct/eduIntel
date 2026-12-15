"""
Phase 9 Step 9.6 tests: Live Examinations & Quizzes —
End-to-End Real PostgreSQL 16 (`eduintel_app` + FORCE RLS) + Redis Verification:
- Schema validation & RBAC invariants
- Cross-tenant & cross-section IDOR protection + live answer-key stripping
- WS `exam.submit` -> `exam.receipt` + `exam.progress`
- Idempotent `client_submission_id` replay vs duplicate rejection + concurrent double-submit race
- Reconnect `exam.sync` recovery & HTTP `POST /exams/{id}/submit` fallback
- Server `clock_timestamp()` deadline auto-expiry
- Prometheus `eduintel_ws_exam_events_total` metrics
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import text

from app.admin.models import Timetable
from app.auth.security import create_access_token, hash_password
from app.core.database import AsyncSessionLocal
from app.core.tenant import PILOT_INSTITUTION_UUID
from app.exams.schemas import LiveExamCreate, LiveExamQuestionCreate
from app.exams.service import submit_exam_answer
from app.institutions.models import Institution, InstitutionMembership
from app.main import app
from app.observability.metrics import render_all_prometheus_metrics, reset_metrics
from app.realtime import router as realtime_router
from app.realtime.auth import WSIdentityContext, authorize_inbound_event
from app.realtime.exams import ws_exam_coordinator
from app.realtime.manager import websocket_manager
from app.realtime.schemas import WSEventType, WSExamSubmitPayload
from app.users.models import StudentProfile, TeacherProfile, User


class _StubWebSocket:
    def __init__(self, app_obj=None) -> None:
        self.app = app_obj
        self.accepted = False
        self.closed = False
        self.close_code = None
        self.sent_texts: list[str] = []

    async def accept(self) -> None:
        self.accepted = True

    async def send_text(self, payload: str) -> None:
        self.sent_texts.append(payload)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True
        self.close_code = code

    def decoded_envelopes(self) -> list[dict]:
        return [json.loads(raw) for raw in self.sent_texts]


@pytest.fixture(autouse=True)
def _reset_step96_state():
    app.dependency_overrides.clear()
    websocket_manager._draining = False
    reset_metrics()
    yield
    websocket_manager._draining = False
    reset_metrics()


@pytest_asyncio.fixture
async def live_exam_client():
    app.dependency_overrides.clear()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


async def _seed_user_real_db(
    *,
    inst_id: uuid.UUID,
    role: str,
    grade: str = "10",
    section: str = "A",
) -> tuple[uuid.UUID, str]:
    uid = uuid.uuid4()
    unique = uuid.uuid4().hex[:8]
    async with AsyncSessionLocal() as db:
        async with db.begin():
            await db.execute(
                text("SELECT set_config('app.current_institution_id', :inst_id, true)"),
                {"inst_id": str(inst_id)},
            )
            await db.execute(
                text("SELECT set_config('app.is_platform_admin', 'true', true)")
            )
            existing_inst = (
                await db.execute(
                    text("SELECT 1 FROM public.institutions WHERE id = :id"),
                    {"id": inst_id},
                )
            ).fetchone()
            if existing_inst is None:
                db.add(
                    Institution(
                        id=inst_id,
                        name=f"Exam Inst {unique}",
                        slug=f"exam-inst-{unique}",
                        is_active=True,
                    )
                )
                await db.flush()

            user = User(
                id=uid,
                email=f"exam-{role}-{unique}@example.com",
                name=f"Exam {role.capitalize()} {unique}",
                hashed_password=hash_password("TestPassword123!"),
                role=role,
                is_active=True,
                is_platform_admin=False,
            )
            db.add(user)
            await db.flush()

            db.add(
                InstitutionMembership(
                    id=uuid.uuid4(),
                    institution_id=inst_id,
                    user_id=uid,
                    role=role,
                    status="active",
                )
            )
            if role == "student":
                db.add(
                    StudentProfile(
                        institution_id=inst_id,
                        user_id=uid,
                        grade=grade,
                        section=section,
                    )
                )
            elif role == "teacher":
                db.add(
                    TeacherProfile(
                        institution_id=inst_id,
                        user_id=uid,
                        department="Science",
                        subjects="Physics",
                    )
                )
                db.add(
                    Timetable(
                        institution_id=inst_id,
                        class_section=f"{grade}-{section}",
                        day_of_week="Wednesday",
                        period=3,
                        subject="Physics",
                        teacher_id=uid,
                        created_by=uid,
                    )
                )
    return uid, create_access_token({"sub": str(uid), "role": role})


async def _cleanup_exam_tenants(inst_ids: list[uuid.UUID], user_ids: list[uuid.UUID]) -> None:
    async with AsyncSessionLocal() as db:
        async with db.begin():
            for inst_id in inst_ids:
                await db.execute(
                    text("SELECT set_config('app.current_institution_id', :inst_id, true)"),
                    {"inst_id": str(inst_id)},
                )
                for tbl in (
                    "live_exam_submissions",
                    "live_exam_questions",
                    "live_exams",
                    "timetable_entries",
                    "student_profiles",
                    "teacher_profiles",
                ):
                    await db.execute(
                        text(f"DELETE FROM public.{tbl} WHERE institution_id = :inst_id"),
                        {"inst_id": inst_id},
                    )
                await db.execute(
                    text("DELETE FROM public.institution_memberships WHERE institution_id = :inst_id"),
                    {"inst_id": inst_id},
                )
            for uid in user_ids:
                await db.execute(
                    text("DELETE FROM public.users WHERE id = :uid"),
                    {"uid": uid},
                )
            for inst_id in inst_ids:
                await db.execute(
                    text("DELETE FROM public.institutions WHERE id = :inst_id"),
                    {"inst_id": inst_id},
                )


def test_exam_schema_bounds_and_rbac_invariants():
    with pytest.raises(ValidationError):
        LiveExamCreate(
            title="Optics Quiz",
            subject="Physics",
            class_section="10-A",
            duration_seconds=10,
            questions=[
                LiveExamQuestionCreate(
                    prompt_text="Speed of light?",
                    options=["3e8 m/s", "3e6 m/s"],
                    correct_option_index=0,
                )
            ],
        )

    with pytest.raises(ValidationError):
        LiveExamQuestionCreate(
            prompt_text="Invalid key index",
            options=["A", "B"],
            correct_option_index=2,
        )

    with pytest.raises(ValidationError):
        WSExamSubmitPayload(
            exam_id=uuid.uuid4(),
            question_id=uuid.uuid4(),
            selected_option_index=7,
        )

    student_ctx = WSIdentityContext(
        user_id=uuid.uuid4(),
        institution_id=PILOT_INSTITUTION_UUID,
        role="student",
        is_platform_admin=False,
        correlation_id="corr-exam-s96",
        authenticated_at=datetime.now(UTC),
    )
    teacher_ctx = WSIdentityContext(
        user_id=uuid.uuid4(),
        institution_id=PILOT_INSTITUTION_UUID,
        role="teacher",
        is_platform_admin=False,
        correlation_id="corr-exam-t96",
        authenticated_at=datetime.now(UTC),
    )

    assert authorize_inbound_event(student_ctx, WSEventType.EXAM_SUBMIT)[0] is True
    assert authorize_inbound_event(student_ctx, WSEventType.EXAM_SYNC)[0] is True
    assert authorize_inbound_event(teacher_ctx, WSEventType.EXAM_SUBMIT)[0] is False
    assert authorize_inbound_event(teacher_ctx, WSEventType.EXAM_SYNC)[0] is True
    for server_only in (
        WSEventType.EXAM_STARTED,
        WSEventType.EXAM_QUESTION,
        WSEventType.EXAM_TICK,
        WSEventType.EXAM_RECEIPT,
        WSEventType.EXAM_PROGRESS,
        WSEventType.EXAM_ENDED,
        WSEventType.EXAM_STATE,
    ):
        assert authorize_inbound_event(student_ctx, server_only)[0] is False


@pytest.mark.asyncio
async def test_live_exam_lifecycle_ws_submit_duplicate_and_concurrent_fencing(live_exam_client):
    inst_1 = uuid.uuid4()
    inst_2 = uuid.uuid4()
    teacher_id, tok_teacher = await _seed_user_real_db(
        inst_id=inst_1, role="teacher", grade="10", section="A"
    )
    student_10a_id, tok_student_10a = await _seed_user_real_db(
        inst_id=inst_1, role="student", grade="10", section="A"
    )
    student_10b_id, tok_student_10b = await _seed_user_real_db(
        inst_id=inst_1, role="student", grade="10", section="B"
    )
    other_student_id, tok_other_school = await _seed_user_real_db(
        inst_id=inst_2, role="student", grade="10", section="A"
    )

    orig_pubsub = websocket_manager._pubsub_enabled_override
    websocket_manager._pubsub_enabled_override = False
    conn_s = None
    conn_t = None

    try:
        # 1. Unassigned teacher cannot create exam for 10-B
        denied_create = await live_exam_client.post(
            "/exams/",
            json={
                "title": "Unauthorized Section Quiz",
                "subject": "Physics",
                "class_section": "10-B",
                "duration_seconds": 120,
                "questions": [
                    {
                        "prompt_text": "Unit of force?",
                        "options": ["Newton", "Joule"],
                        "correct_option_index": 0,
                    }
                ],
            },
            headers={"Authorization": f"Bearer {tok_teacher}"},
        )
        assert denied_create.status_code == 403

        # 2. Assigned teacher creates 10-A DRAFT exam with 2 questions
        create_resp = await live_exam_client.post(
            "/exams/",
            json={
                "title": "Kinematics Sprint",
                "subject": "Physics",
                "class_section": "10-A",
                "duration_seconds": 120,
                "questions": [
                    {
                        "prompt_text": "SI unit of velocity?",
                        "options": ["m/s", "m/s^2", "kg", "Watt"],
                        "correct_option_index": 0,
                        "marks": 2,
                    },
                    {
                        "prompt_text": "Slope of velocity-time graph gives?",
                        "options": ["Distance", "Acceleration", "Momentum", "Mass"],
                        "correct_option_index": 1,
                        "marks": 3,
                    },
                ],
            },
            headers={"Authorization": f"Bearer {tok_teacher}"},
        )
        assert create_resp.status_code == 201, create_resp.text
        exam_data = create_resp.json()
        exam_id = exam_data["id"]
        q1_id = exam_data["questions"][0]["id"]
        q2_id = exam_data["questions"][1]["id"]
        assert exam_data["status"] == "DRAFT"
        assert exam_data["total_marks"] == 5

        # Student cannot see DRAFT exam
        student_list_draft = await live_exam_client.get(
            "/exams/",
            headers={"Authorization": f"Bearer {tok_student_10a}"},
        )
        assert student_list_draft.status_code == 200
        assert student_list_draft.json() == []

        # Connect WebSocket classroom sockets for teacher & 10-A student
        ws_student = _StubWebSocket()
        ws_teacher = _StubWebSocket()
        conn_s = await websocket_manager.connect(
            ws_student,
            correlation_id="corr-exam-stud1",
            identity=WSIdentityContext(
                user_id=student_10a_id,
                institution_id=inst_1,
                role="student",
                is_platform_admin=False,
                correlation_id="corr-exam-stud1",
                authenticated_at=datetime.now(UTC),
            ),
            send_welcome=False,
        )
        conn_t = await websocket_manager.connect(
            ws_teacher,
            correlation_id="corr-exam-teach1",
            identity=WSIdentityContext(
                user_id=teacher_id,
                institution_id=inst_1,
                role="teacher",
                is_platform_admin=False,
                correlation_id="corr-exam-teach1",
                authenticated_at=datetime.now(UTC),
            ),
            send_welcome=False,
        )
        assert conn_s and conn_t
        await websocket_manager.join_room(conn_s.connection_id, "10-a", class_section="10-A")
        await websocket_manager.join_room(conn_t.connection_id, "10-a", class_section="10-A")

        # 3. Launch live exam -> pushes exam.started + 2 exam.question frames WITHOUT answer keys
        start_resp = await live_exam_client.post(
            f"/exams/{exam_id}/start",
            headers={"Authorization": f"Bearer {tok_teacher}"},
        )
        assert start_resp.status_code == 200, start_resp.text
        assert start_resp.json()["status"] == "LIVE"
        assert start_resp.json()["seconds_remaining"] > 0
        await asyncio.sleep(0.08)

        s_envs = ws_student.decoded_envelopes()
        assert any(e["type"] == "exam.started" and e["payload"]["exam_id"] == exam_id for e in s_envs)
        q_envs = [e for e in s_envs if e["type"] == "exam.question"]
        assert len(q_envs) == 2
        assert all("correct_option_index" not in e["payload"] for e in q_envs)

        # Student GET /exams/{id} omits correct_option_index while LIVE
        s_detail = await live_exam_client.get(
            f"/exams/{exam_id}",
            headers={"Authorization": f"Bearer {tok_student_10a}"},
        )
        assert s_detail.status_code == 200
        assert all(q["correct_option_index"] is None for q in s_detail.json()["questions"])

        # Cross-section (10-B) & cross-tenant (inst_2) fail closed
        assert (
            await live_exam_client.get(
                f"/exams/{exam_id}",
                headers={"Authorization": f"Bearer {tok_student_10b}"},
            )
        ).status_code == 403
        assert (
            await live_exam_client.get(
                f"/exams/{exam_id}",
                headers={"Authorization": f"Bearer {tok_other_school}"},
            )
        ).status_code == 404

        # 4. Student submits Q1 via WebSocket -> persisted in real PG + returns exam.receipt
        client_sub_id = f"{exam_id}{q1_id}".replace("-", "")[:64]
        ok_sub, fatal_sub, _ = await realtime_router._handle_inbound_text(
            conn_s,
            json.dumps(
                {
                    "version": 1,
                    "type": "exam.submit",
                    "payload": {
                        "exam_id": exam_id,
                        "question_id": q1_id,
                        "selected_option_index": 0,
                        "client_submission_id": client_sub_id,
                    },
                }
            ),
            "corr-exam-stud1",
        )
        assert ok_sub is True and fatal_sub is None
        await asyncio.sleep(0.05)

        receipts = [e for e in ws_student.decoded_envelopes() if e["type"] == "exam.receipt"]
        assert len(receipts) == 1
        assert receipts[0]["payload"]["status"] == "ACCEPTED"
        assert "is_correct" not in receipts[0]["payload"]
        assert any(
            e["type"] == "exam.progress" and e["payload"]["submission_count"] == 1
            for e in ws_teacher.decoded_envelopes()
        )

        # 5. Idempotent replay with same client_submission_id
        ok_replay, _, _ = await realtime_router._handle_inbound_text(
            conn_s,
            json.dumps(
                {
                    "version": 1,
                    "type": "exam.submit",
                    "payload": {
                        "exam_id": exam_id,
                        "question_id": q1_id,
                        "selected_option_index": 0,
                        "client_submission_id": client_sub_id,
                    },
                }
            ),
            "corr-exam-stud1",
        )
        assert ok_replay is True
        await asyncio.sleep(0.05)
        assert ws_student.decoded_envelopes()[-1]["payload"]["status"] == "IDEMPOTENT_REPLAY"

        # 6. Duplicate changed answer rejected while preserving original selection (0)
        ok_dup, _, _ = await realtime_router._handle_inbound_text(
            conn_s,
            json.dumps(
                {
                    "version": 1,
                    "type": "exam.submit",
                    "payload": {
                        "exam_id": exam_id,
                        "question_id": q1_id,
                        "selected_option_index": 2,
                    },
                }
            ),
            "corr-exam-stud1",
        )
        assert ok_dup is True
        await asyncio.sleep(0.05)
        dup_env = [e for e in ws_student.decoded_envelopes() if e["type"] == "exam.receipt"][-1]
        assert dup_env["payload"]["status"] == "DUPLICATE_REJECTED"
        assert dup_env["payload"]["selected_option_index"] == 0

        # 7. Concurrent double-submit race on Q2 across two separate DB sessions -> exactly 1 ACCEPTED, 1 DUPLICATE_REJECTED
        async def _concurrent_submit(choice: int) -> str:
            async with AsyncSessionLocal() as db:
                async with db.begin():
                    await db.execute(
                        text("SELECT set_config('app.current_institution_id', :inst_id, true)"),
                        {"inst_id": str(inst_1)},
                    )
                    res = await submit_exam_answer(
                        db,
                        institution_id=inst_1,
                        student_id=student_10a_id,
                        exam_id=uuid.UUID(exam_id),
                        question_id=uuid.UUID(q2_id),
                        selected_option_index=choice,
                    )
                    return res.receipt.status

        race_outcomes = await asyncio.gather(_concurrent_submit(1), _concurrent_submit(3))
        assert sorted(race_outcomes) == ["ACCEPTED", "DUPLICATE_REJECTED"]

        # 8. Teacher monitor verifies 1 participant, 2 submissions
        mon = await live_exam_client.get(
            f"/exams/{exam_id}/monitor",
            headers={"Authorization": f"Bearer {tok_teacher}"},
        )
        assert mon.status_code == 200
        assert mon.json()["total_submissions"] == 2
        assert mon.json()["participant_count"] == 1

        # 9. Reconnect `exam.sync` while LIVE
        ok_sync, _, _ = await realtime_router._handle_inbound_text(
            conn_s,
            json.dumps({"version": 1, "type": "exam.sync", "payload": {"exam_id": exam_id}}),
            "corr-exam-stud1",
        )
        assert ok_sync is True
        await asyncio.sleep(0.05)
        sync_env = [e for e in ws_student.decoded_envelopes() if e["type"] == "exam.state"][-1]
        assert len(sync_env["payload"]["my_submissions"]) == 2
        assert sync_env["payload"]["earned_marks"] is None

        # 10. End exam -> `exam.ended` reveals answer keys and student detail reveals earned_marks
        end_resp = await live_exam_client.post(
            f"/exams/{exam_id}/end",
            headers={"Authorization": f"Bearer {tok_teacher}"},
        )
        assert end_resp.status_code == 200
        assert end_resp.json()["status"] == "ENDED"
        await asyncio.sleep(0.05)
        assert any(e["type"] == "exam.ended" for e in ws_student.decoded_envelopes())

        after_detail = await live_exam_client.get(
            f"/exams/{exam_id}",
            headers={"Authorization": f"Bearer {tok_student_10a}"},
        )
        assert after_detail.status_code == 200
        assert after_detail.json()["questions"][0]["correct_option_index"] == 0
        assert after_detail.json()["earned_marks"] is not None

        # Late HTTP submission after ENDED returns 409 EXAM_DEADLINE_EXPIRED
        late_http = await live_exam_client.post(
            f"/exams/{exam_id}/submit",
            json={"question_id": q1_id, "selected_option_index": 0},
            headers={"Authorization": f"Bearer {tok_student_10a}"},
        )
        assert late_http.status_code == 409
        assert late_http.json()["detail"]["code"] == "EXAM_DEADLINE_EXPIRED"

        metrics_txt = render_all_prometheus_metrics()
        assert 'eduintel_ws_exam_events_total{event_type="exam.submit",outcome="accepted"}' in metrics_txt
        assert 'eduintel_ws_exam_events_total{event_type="exam.started",outcome="broadcast"}' in metrics_txt
    finally:
        await ws_exam_coordinator.shutdown()
        if conn_s is not None:
            await websocket_manager.disconnect(conn_s.connection_id)
        if conn_t is not None:
            await websocket_manager.disconnect(conn_t.connection_id)
        websocket_manager._pubsub_enabled_override = orig_pubsub
        await _cleanup_exam_tenants(
            [inst_1, inst_2],
            [teacher_id, student_10a_id, student_10b_id, other_student_id],
        )


@pytest.mark.asyncio
async def test_server_clock_expiry_auto_closes_and_http_fallback_submit(live_exam_client):
    inst_id = uuid.uuid4()
    teacher_id, tok_teacher = await _seed_user_real_db(
        inst_id=inst_id, role="teacher", grade="10", section="A"
    )
    student_id, tok_student = await _seed_user_real_db(
        inst_id=inst_id, role="student", grade="10", section="A"
    )

    try:
        created = await live_exam_client.post(
            "/exams/",
            json={
                "title": "Expiry & HTTP Fallback Check",
                "subject": "Chemistry",
                "class_section": "10-A",
                "duration_seconds": 60,
                "questions": [
                    {
                        "prompt_text": "Atomic number of Carbon?",
                        "options": ["6", "12"],
                        "correct_option_index": 0,
                        "marks": 4,
                    },
                    {
                        "prompt_text": "Atomic number of Oxygen?",
                        "options": ["6", "8"],
                        "correct_option_index": 1,
                        "marks": 4,
                    },
                ],
            },
            headers={"Authorization": f"Bearer {tok_teacher}"},
        )
        assert created.status_code == 201
        exam_id = created.json()["id"]
        q1_id = created.json()["questions"][0]["id"]
        q2_id = created.json()["questions"][1]["id"]

        assert (
            await live_exam_client.post(
                f"/exams/{exam_id}/start",
                headers={"Authorization": f"Bearer {tok_teacher}"},
            )
        ).status_code == 200

        # HTTP fallback works while LIVE
        http_ok = await live_exam_client.post(
            f"/exams/{exam_id}/submit",
            json={"question_id": q1_id, "selected_option_index": 0},
            headers={"Authorization": f"Bearer {tok_student}"},
        )
        assert http_ok.status_code == 200
        assert http_ok.json()["status"] == "ACCEPTED"

        # Force DB deadline into the past using clock_timestamp()
        async with AsyncSessionLocal() as db:
            async with db.begin():
                await db.execute(
                    text("SELECT set_config('app.current_institution_id', :inst_id, true)"),
                    {"inst_id": str(inst_id)},
                )
                await db.execute(
                    text(
                        """
                        UPDATE public.live_exams
                        SET started_at = clock_timestamp() - interval '90 seconds',
                            ends_at = clock_timestamp() - interval '5 seconds'
                        WHERE id = :eid AND institution_id = :inst_id
                        """
                    ),
                    {"eid": uuid.UUID(exam_id), "inst_id": inst_id},
                )

        # Late HTTP submit rejected by authoritative DB deadline and auto-transitions status -> ENDED
        late_resp = await live_exam_client.post(
            f"/exams/{exam_id}/submit",
            json={"question_id": q2_id, "selected_option_index": 1},
            headers={"Authorization": f"Bearer {tok_student}"},
        )
        assert late_resp.status_code == 409
        assert late_resp.json()["detail"]["code"] == "EXAM_DEADLINE_EXPIRED"

        detail = await live_exam_client.get(
            f"/exams/{exam_id}",
            headers={"Authorization": f"Bearer {tok_student}"},
        )
        assert detail.status_code == 200
        assert detail.json()["status"] == "ENDED"
        assert detail.json()["earned_marks"] == 4
    finally:
        await ws_exam_coordinator.shutdown()
        await _cleanup_exam_tenants([inst_id], [teacher_id, student_id])
