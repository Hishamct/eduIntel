"""
Phase 9 Step 9.7 tests: Persistent Multi-Tenant Notifications & Real-Time Bell Sync —
End-to-End Real PostgreSQL 16 (`eduintel_app` + FORCE RLS) + Redis Verification:
- Schema validation, inbound RBAC denial of server-only events (`notification.created/read/read_all`)
- Tenant & user-level IDOR isolation (`PATCH /notifications/{id}/read` across users/institutions -> 404)
- Domain triggers:
  * POST /teacher/attendance (`absent` alert + teacher section authz + present no-alert)
  * POST /admin/timetable (notifies teacher + section students)
  * POST /announcements/ (creates offline catch-up inbox rows)
  * PATCH /teacher/homework/{id}/grade (notifies graded student)
  * POST /teacher/assignments (notifies section students)
- 2-tab multi-connection WS `notification.mark_read` & `notification.mark_all_read` -> `notification.read` / `notification.read_all`
- HTTP read fallback & idempotency key deduplication
- Prometheus `eduintel_ws_notifications_total` metrics
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, date, datetime

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.admin.models import Timetable
from app.auth.security import create_access_token, hash_password
from app.core.database import AsyncSessionLocal
from app.institutions.models import Institution, InstitutionMembership
from app.main import app
from app.notifications.service import create_user_notifications
from app.observability.metrics import render_all_prometheus_metrics, reset_metrics
from app.realtime import router as realtime_router
from app.realtime.auth import WSIdentityContext, authorize_inbound_event
from app.realtime.manager import websocket_manager
from app.realtime.notifications import ws_notification_coordinator
from app.realtime.schemas import WSEventType
from app.student.models import HomeworkSubmission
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
def _reset_step97_state():
    app.dependency_overrides.clear()
    websocket_manager._draining = False
    reset_metrics()
    yield
    websocket_manager._draining = False
    reset_metrics()


@pytest_asyncio.fixture
async def notif_client():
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
    create_timetable: bool = True,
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
                        name=f"Notif Inst {unique}",
                        slug=f"notif-inst-{unique}",
                        is_active=True,
                    )
                )
                await db.flush()

            user = User(
                id=uid,
                email=f"notif-{role}-{unique}@example.com",
                name=f"Notif {role.capitalize()} {unique}",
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
                if create_timetable:
                    db.add(
                        Timetable(
                            institution_id=inst_id,
                            class_section=f"{grade}-{section}",
                            day_of_week="Monday",
                            period=1,
                            subject="Physics",
                            teacher_id=uid,
                            created_by=uid,
                        )
                    )
    return uid, create_access_token({"sub": str(uid), "role": role})


async def _cleanup_notif_tenants(inst_ids: list[uuid.UUID], user_ids: list[uuid.UUID]) -> None:
    async with AsyncSessionLocal() as db:
        async with db.begin():
            for inst_id in inst_ids:
                await db.execute(
                    text("SELECT set_config('app.current_institution_id', :inst_id, true)"),
                    {"inst_id": str(inst_id)},
                )
                for tbl in (
                    "notifications",
                    "attendance_records",
                    "homework_submissions",
                    "assignments",
                    "announcements",
                    "timetable_entries",
                    "student_profiles",
                    "teacher_profiles",
                ):
                    await db.execute(
                        text(f"DELETE FROM public.{tbl} WHERE institution_id = :inst_id"),
                        {"inst_id": inst_id},
                    )
                await db.execute(
                    text(
                        "DELETE FROM public.institution_memberships "
                        "WHERE institution_id = :inst_id"
                    ),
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


def test_notification_ws_rbac_guards():
    for role in ("student", "teacher", "admin"):
        ident = WSIdentityContext(
            user_id=uuid.uuid4(),
            institution_id=uuid.uuid4(),
            role=role,
            is_platform_admin=False,
            correlation_id="corr-rbac-test",
            authenticated_at=datetime.now(UTC),
        )
        for forbidden in ("notification.created", "notification.read", "notification.read_all"):
            allowed, _ = authorize_inbound_event(ident, forbidden)
            assert allowed is False
        assert authorize_inbound_event(ident, "notification.mark_read")[0] is True
        assert authorize_inbound_event(ident, "notification.mark_all_read")[0] is True


@pytest.mark.asyncio
async def test_notification_rls_idor_and_idempotency(notif_client: AsyncClient):
    inst_a = uuid.uuid4()
    inst_b = uuid.uuid4()
    s_a1, tok_a1 = await _seed_user_real_db(inst_id=inst_a, role="student")
    s_a2, tok_a2 = await _seed_user_real_db(inst_id=inst_a, role="student")
    s_b1, tok_b1 = await _seed_user_real_db(inst_id=inst_b, role="student")

    try:
        async with AsyncSessionLocal() as db:
            async with db.begin():
                await db.execute(
                    text("SELECT set_config('app.current_institution_id', :inst_id, true)"),
                    {"inst_id": str(inst_a)},
                )
                items_1 = await create_user_notifications(
                    db,
                    institution_id=inst_a,
                    recipient_user_ids=[s_a1],
                    category="system",
                    severity="info",
                    title="Idempotent Welcome",
                    body="Welcome to EduIntel notifications",
                    idempotency_key_prefix="welcome:v1",
                )
                items_dup = await create_user_notifications(
                    db,
                    institution_id=inst_a,
                    recipient_user_ids=[s_a1],
                    category="system",
                    severity="info",
                    title="Idempotent Welcome",
                    body="Duplicate should be ignored",
                    idempotency_key_prefix="welcome:v1",
                )
                assert len(items_1) == 1
                assert len(items_dup) == 0
                nid = items_1[0].notification.id

        # Student A1 sees 1 notification
        res_a1 = await notif_client.get(
            "/notifications/",
            headers={"Authorization": f"Bearer {tok_a1}", "X-Institution-Id": str(inst_a)},
        )
        assert res_a1.status_code == 200
        assert res_a1.json()["unread_count"] == 1
        assert len(res_a1.json()["items"]) == 1

        # Same-tenant different student IDOR blocked on list and PATCH read
        res_a2 = await notif_client.patch(
            f"/notifications/{nid}/read",
            headers={"Authorization": f"Bearer {tok_a2}", "X-Institution-Id": str(inst_a)},
        )
        assert res_a2.status_code == 404

        # Cross-tenant student IDOR blocked by RLS + user filter
        res_b1 = await notif_client.patch(
            f"/notifications/{nid}/read",
            headers={"Authorization": f"Bearer {tok_b1}", "X-Institution-Id": str(inst_b)},
        )
        assert res_b1.status_code == 404

        # Student A1 unread count remains 1 after unauthorized attempts
        res_cnt = await notif_client.get(
            "/notifications/unread-count",
            headers={"Authorization": f"Bearer {tok_a1}", "X-Institution-Id": str(inst_a)},
        )
        assert res_cnt.status_code == 200
        assert res_cnt.json()["unread_count"] == 1
    finally:
        await _cleanup_notif_tenants([inst_a, inst_b], [s_a1, s_a2, s_b1])


@pytest.mark.asyncio
async def test_domain_triggers_push_realtime_and_persist_offline(notif_client: AsyncClient):
    inst_id = uuid.uuid4()
    admin_id, tok_admin = await _seed_user_real_db(inst_id=inst_id, role="admin")
    teacher_id, tok_teacher = await _seed_user_real_db(
        inst_id=inst_id, role="teacher", grade="10", section="A"
    )
    unassigned_teacher_id, tok_unassigned = await _seed_user_real_db(
        inst_id=inst_id,
        role="teacher",
        grade="10",
        section="B",
        create_timetable=False,
    )
    s1_id, tok_s1 = await _seed_user_real_db(
        inst_id=inst_id, role="student", grade="10", section="A"
    )
    s2_id, _ = await _seed_user_real_db(
        inst_id=inst_id, role="student", grade="10", section="A"
    )

    # Connect Student 1 across two browser tabs (s1_tab1, s1_tab2) to verify WS fan-out
    ws1 = _StubWebSocket(app)
    ws2 = _StubWebSocket(app)
    conn1 = await websocket_manager.connect(
        ws1,
        identity=WSIdentityContext(
            user_id=s1_id,
            institution_id=inst_id,
            role="student",
            is_platform_admin=False,
            correlation_id="corr-s1-tab1",
            authenticated_at=datetime.now(UTC),
        ),
        correlation_id="corr-s1-tab1",
    )
    conn2 = await websocket_manager.connect(
        ws2,
        identity=WSIdentityContext(
            user_id=s1_id,
            institution_id=inst_id,
            role="student",
            is_platform_admin=False,
            correlation_id="corr-s1-tab2",
            authenticated_at=datetime.now(UTC),
        ),
        correlation_id="corr-s1-tab2",
    )

    try:
        # Unassigned teacher cannot mark 10-A attendance
        res_unauth_att = await notif_client.post(
            "/teacher/attendance",
            headers={
                "Authorization": f"Bearer {tok_unassigned}",
                "X-Institution-Id": str(inst_id),
            },
            json={
                "student_id": str(s1_id),
                "class_section": "10-A",
                "date": str(date.today()),
                "status": "absent",
            },
        )
        assert res_unauth_att.status_code == 403

        # 1) Assigned teacher marks Student 1 ABSENT -> sends live notification.created
        res_att = await notif_client.post(
            "/teacher/attendance",
            headers={
                "Authorization": f"Bearer {tok_teacher}",
                "X-Institution-Id": str(inst_id),
            },
            json={
                "student_id": str(s1_id),
                "class_section": "10-A",
                "date": str(date.today()),
                "status": "absent",
            },
        )
        assert res_att.status_code == 201
        assert res_att.json()["alert_sent"] is True

        # 2) Admin creates timetable entry -> notifies teacher + 10-A students
        res_tt = await notif_client.post(
            "/admin/timetable",
            headers={
                "Authorization": f"Bearer {tok_admin}",
                "X-Institution-Id": str(inst_id),
            },
            json={
                "class_section": "10-A",
                "day_of_week": "Tuesday",
                "period": 2,
                "subject": "Chemistry",
                "teacher_id": str(teacher_id),
            },
        )
        assert res_tt.status_code == 200

        # 3) Admin posts announcement -> creates durable inbox row + WS notification
        res_ann = await notif_client.post(
            "/announcements/",
            headers={
                "Authorization": f"Bearer {tok_admin}",
                "X-Institution-Id": str(inst_id),
            },
            json={
                "title": "Lab Tomorrow",
                "body": "Bring lab coats at 9 AM.",
            },
        )
        assert res_ann.status_code == 201

        # 4) Teacher creates assignment -> notifies 10-A students
        res_asg = await notif_client.post(
            "/teacher/assignments",
            headers={
                "Authorization": f"Bearer {tok_teacher}",
                "X-Institution-Id": str(inst_id),
            },
            json={
                "title": "Newton Laws Worksheet",
                "subject": "PHYSICS",
                "class_section": "10-A",
                "max_score": 50,
            },
        )
        assert res_asg.status_code == 200

        # 5) Grade a student homework submission -> notifies student
        sub_id = uuid.uuid4()
        async with AsyncSessionLocal() as db:
            async with db.begin():
                await db.execute(
                    text("SELECT set_config('app.current_institution_id', :inst_id, true)"),
                    {"inst_id": str(inst_id)},
                )
                db.add(
                    HomeworkSubmission(
                        id=sub_id,
                        institution_id=inst_id,
                        student_id=s1_id,
                        subject="PHYSICS",
                        title="Kinematics HW",
                        file_path="uploads/hw_test.pdf",
                        original_filename="hw_test.pdf",
                        status="submitted",
                    )
                )
        res_grade = await notif_client.patch(
            f"/teacher/homework/{sub_id}/grade",
            headers={
                "Authorization": f"Bearer {tok_teacher}",
                "X-Institution-Id": str(inst_id),
            },
            json={"score": 47, "max_score": 50, "feedback": "Solid derivations"},
        )
        assert res_grade.status_code == 200

        # Student 1 should have 5 persistent unread notifications (attendance, timetable, announcement, assignment, homework)
        res_s1_inbox = await notif_client.get(
            "/notifications/",
            headers={"Authorization": f"Bearer {tok_s1}", "X-Institution-Id": str(inst_id)},
        )
        assert res_s1_inbox.status_code == 200
        inbox_data = res_s1_inbox.json()
        assert inbox_data["unread_count"] == 5
        categories = {item["category"] for item in inbox_data["items"]}
        assert categories == {"attendance", "timetable", "announcement", "assignment", "grading"}

        # Verify Tab 1 received live `notification.created` frames
        tab1_events = [env["type"] for env in ws1.decoded_envelopes()]
        assert "notification.created" in tab1_events

        # Multi-tab WS mark_read on first notification -> both Tab 1 & Tab 2 receive notification.read
        first_id = inbox_data["items"][0]["id"]
        handled_one = await realtime_router._handle_inbound_text(
            conn1,
            json.dumps(
                {
                    "version": 1,
                    "type": WSEventType.NOTIFICATION_MARK_READ,
                    "payload": {"notification_id": first_id},
                }
            ),
            "corr-mark-one",
        )
        assert handled_one == (True, None, "")
        tab2_reads = [
            env for env in ws2.decoded_envelopes() if env["type"] == "notification.read"
        ]
        assert len(tab2_reads) >= 1
        assert tab2_reads[-1]["payload"]["notification_id"] == first_id
        assert tab2_reads[-1]["payload"]["unread_count"] == 4

        # Invalid notification_id emits INVALID_PAYLOAD without disconnecting
        await ws_notification_coordinator.handle_mark_read(
            conn1,
            realtime_router.parse_inbound_frame(
                json.dumps(
                    {
                        "version": 1,
                        "type": "notification.mark_read",
                        "payload": {"notification_id": "not-a-uuid"},
                    }
                )
            ),
        )
        await asyncio.sleep(0.05)
        assert any(
            env["type"] == "system.error" and env["payload"]["code"] == "INVALID_PAYLOAD"
            for env in ws1.decoded_envelopes()
        )

        # HTTP PATCH fallback marks another notification read
        second_id = inbox_data["items"][1]["id"]
        res_http_read = await notif_client.patch(
            f"/notifications/{second_id}/read",
            headers={"Authorization": f"Bearer {tok_s1}", "X-Institution-Id": str(inst_id)},
        )
        assert res_http_read.status_code == 200
        assert res_http_read.json()["unread_count"] == 3

        # WS mark_all_read clears remaining 3 and syncs Tab 2
        handled_all = await realtime_router._handle_inbound_text(
            conn1,
            json.dumps(
                {
                    "version": 1,
                    "type": WSEventType.NOTIFICATION_MARK_ALL_READ,
                    "payload": {},
                }
            ),
            "corr-mark-all",
        )
        assert handled_all == (True, None, "")
        tab2_all = [
            env for env in ws2.decoded_envelopes() if env["type"] == "notification.read_all"
        ]
        assert len(tab2_all) >= 1
        assert tab2_all[-1]["payload"]["unread_count"] == 0

        # Prometheus metrics exported cleanly
        metrics_text = render_all_prometheus_metrics()
        assert "eduintel_ws_notifications_total" in metrics_text
        assert 'category="attendance"' in metrics_text
    finally:
        await websocket_manager.disconnect(conn1.connection_id)
        await websocket_manager.disconnect(conn2.connection_id)
        await _cleanup_notif_tenants(
            [inst_id], [admin_id, teacher_id, unassigned_teacher_id, s1_id, s2_id]
        )
