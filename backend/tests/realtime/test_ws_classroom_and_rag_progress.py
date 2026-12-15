"""
Phase 9 Step 9.5 tests: DB-Verified Classroom Rooms, Roster Sync,
Live Announcements, and Post-Commit Worker `rag.progress` / `job.status` Pushes.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.models import Timetable
from app.auth.security import decode_access_token
from app.core.redis import redis_manager
from app.core.tenant import PILOT_INSTITUTION_UUID
from app.jobs.registry import JobExecutionContext, job_registry
from app.jobs.service import enqueue_job
from app.jobs.worker import ClaimedJobRecord, _emit_job_status_event
from app.observability.metrics import render_all_prometheus_metrics, reset_metrics
from app.rag.jobs import handle_rag_ingest_study_material
from app.realtime import router as realtime_router
from app.realtime.auth import WSIdentityContext, authorize_inbound_event
from app.realtime.classroom import normalize_room_id, verify_classroom_access
from app.realtime.manager import WebSocketManager, websocket_manager
from app.realtime.presence import RedisRoomRosterTracker
from app.realtime.schemas import (
    WSClassroomAnnouncePayload,
    WSClassroomJoinPayload,
    WSEnvelope,
    WSEventType,
    build_classroom_announcement_envelope,
)
from app.teacher.models import StudyMaterial
from tests.conftest import _provision_user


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
def _reset_step95_metrics():
    reset_metrics()
    websocket_manager._draining = False
    yield
    websocket_manager._draining = False
    reset_metrics()


def _new_savepoint_session(db_connection) -> AsyncSession:
    return AsyncSession(
        bind=db_connection,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )


def test_classroom_payload_validation_and_rbac_invariants():
    valid_join = WSClassroomJoinPayload(class_section=" 10-A ")
    assert valid_join.class_section == "10-A"
    assert normalize_room_id(valid_join.class_section) == "10-a"

    # Rejects colons/spaces that could collide with Redis namespaces
    with pytest.raises(ValidationError):
        WSClassroomJoinPayload(class_section="10:A")
    with pytest.raises(ValidationError):
        WSClassroomJoinPayload(class_section="   ")
    with pytest.raises(ValidationError):
        WSClassroomAnnouncePayload(class_section="10-A", message="   ")

    student_ctx = WSIdentityContext(
        user_id=uuid.uuid4(),
        institution_id=PILOT_INSTITUTION_UUID,
        role="student",
        is_platform_admin=False,
        correlation_id="corr-s95-student",
        authenticated_at=datetime.now(UTC),
    )
    teacher_ctx = WSIdentityContext(
        user_id=uuid.uuid4(),
        institution_id=PILOT_INSTITUTION_UUID,
        role="teacher",
        is_platform_admin=False,
        correlation_id="corr-s95-teacher",
        authenticated_at=datetime.now(UTC),
    )

    assert authorize_inbound_event(student_ctx, WSEventType.CLASSROOM_JOIN)[0] is True
    assert authorize_inbound_event(student_ctx, WSEventType.CLASSROOM_LEAVE)[0] is True
    assert authorize_inbound_event(student_ctx, WSEventType.CLASSROOM_ANNOUNCE)[0] is False
    assert authorize_inbound_event(teacher_ctx, WSEventType.CLASSROOM_ANNOUNCE)[0] is True
    for server_only in (
        WSEventType.CLASSROOM_JOINED,
        WSEventType.CLASSROOM_LEFT,
        WSEventType.CLASSROOM_ROSTER,
        WSEventType.CLASSROOM_ANNOUNCEMENT,
        WSEventType.RAG_PROGRESS,
        WSEventType.JOB_STATUS,
    ):
        assert authorize_inbound_event(teacher_ctx, server_only)[0] is False


@pytest.mark.asyncio
async def test_db_verified_classroom_membership_and_room_isolation(db_connection):
    inst_1 = PILOT_INSTITUTION_UUID
    inst_2 = uuid.uuid4()

    tok_student = await _provision_user(db_connection, role="student", institution_id=inst_1)
    tok_teacher = await _provision_user(db_connection, role="teacher", institution_id=inst_1)
    tok_other = await _provision_user(db_connection, role="student", institution_id=inst_2)

    student_id = uuid.UUID(decode_access_token(tok_student)["sub"])
    teacher_id = uuid.UUID(decode_access_token(tok_teacher)["sub"])
    other_inst_student_id = uuid.UUID(decode_access_token(tok_other)["sub"])

    db_session = _new_savepoint_session(db_connection)
    try:
        await db_session.execute(
            text("SELECT set_config('app.current_institution_id', :inst_id, true)"),
            {"inst_id": str(inst_1)},
        )
        # `_provision_user` already creates StudentProfile(grade='10', section='A')
        db_session.add(
            Timetable(
                institution_id=inst_1,
                class_section="10-A",
                day_of_week="Monday",
                period=1,
                subject="Physics",
                teacher_id=teacher_id,
                created_by=teacher_id,
            )
        )
        await db_session.flush()

        student_ctx = WSIdentityContext(
            user_id=student_id,
            institution_id=inst_1,
            role="student",
            is_platform_admin=False,
            correlation_id="corr-room-s1",
            authenticated_at=datetime.now(UTC),
        )
        teacher_ctx = WSIdentityContext(
            user_id=teacher_id,
            institution_id=inst_1,
            role="teacher",
            is_platform_admin=False,
            correlation_id="corr-room-t1",
            authenticated_at=datetime.now(UTC),
        )

        ok_s_10a, _, _ = await verify_classroom_access(db_session, student_ctx, "10-A")
        ok_s_10b, deny_s_10b, _ = await verify_classroom_access(db_session, student_ctx, "10-B")
        assert ok_s_10a is True
        assert ok_s_10b is False
        assert "not enrolled" in deny_s_10b

        ok_t_10a, _, teacher_name = await verify_classroom_access(
            db_session, teacher_ctx, "10-A", require_announce=True
        )
        ok_t_10b, deny_t_10b, _ = await verify_classroom_access(db_session, teacher_ctx, "10-B")
        assert ok_t_10a is True
        assert teacher_name == "Test Teacher"
        assert ok_t_10b is False
        assert "not assigned" in deny_t_10b

        # Verify manager room isolation & announcement scoping across two institutions
        local_mgr = WebSocketManager(pubsub_enabled=False, heartbeat_interval_seconds=60.0)
        ws_s1 = _StubWebSocket()
        ws_s_other_inst = _StubWebSocket()
        ws_t1 = _StubWebSocket()

        conn_s1 = await local_mgr.connect(
            ws_s1,
            correlation_id="corr-test-s1",
            identity=student_ctx,
            send_welcome=False,
        )
        conn_t1 = await local_mgr.connect(
            ws_t1,
            correlation_id="corr-test-t1",
            identity=teacher_ctx,
            send_welcome=False,
        )
        conn_other = await local_mgr.connect(
            ws_s_other_inst,
            correlation_id="corr-other-1",
            identity=WSIdentityContext(
                user_id=other_inst_student_id,
                institution_id=inst_2,
                role="student",
                is_platform_admin=False,
                correlation_id="corr-other-1",
                authenticated_at=datetime.now(UTC),
            ),
            send_welcome=False,
        )
        assert conn_s1 and conn_t1 and conn_other

        await local_mgr.join_room(conn_s1.connection_id, "10-a", class_section="10-A")
        await local_mgr.join_room(conn_t1.connection_id, "10-a", class_section="10-A")
        await local_mgr.join_room(conn_other.connection_id, "10-a", class_section="10-A")

        await local_mgr.send_to_room(
            str(inst_1),
            "10-a",
            build_classroom_announcement_envelope(
                institution_id=str(inst_1),
                class_section="10-A",
                title="Lab Reminder",
                message="Bring optics notebooks tomorrow.",
                posted_by="Test Teacher",
                posted_by_role="teacher",
            ),
        )
        await asyncio.sleep(0.05)

        assert len(ws_s1.sent_texts) == 1
        assert len(ws_t1.sent_texts) == 1
        assert len(ws_s_other_inst.sent_texts) == 0
        assert (
            ws_s1.decoded_envelopes()[0]["payload"]["message"]
            == "Bring optics notebooks tomorrow."
        )

        await local_mgr.shutdown(timeout=1.0)
    finally:
        await db_session.close()


@pytest.mark.asyncio
async def test_classroom_service_router_flow_with_live_db(db_connection, monkeypatch):
    inst_1 = PILOT_INSTITUTION_UUID
    tok_student = await _provision_user(db_connection, role="student", institution_id=inst_1)
    tok_teacher = await _provision_user(db_connection, role="teacher", institution_id=inst_1)
    student_id = uuid.UUID(decode_access_token(tok_student)["sub"])
    teacher_id = uuid.UUID(decode_access_token(tok_teacher)["sub"])

    db_session = _new_savepoint_session(db_connection)
    orig_pubsub = websocket_manager._pubsub_enabled_override
    websocket_manager._pubsub_enabled_override = False
    try:
        await db_session.execute(
            text("SELECT set_config('app.current_institution_id', :inst_id, true)"),
            {"inst_id": str(inst_1)},
        )
        db_session.add(
            Timetable(
                institution_id=inst_1,
                class_section="10-A",
                day_of_week="Tuesday",
                period=2,
                subject="Biology",
                teacher_id=teacher_id,
                created_by=teacher_id,
            )
        )
        await db_session.flush()

        @asynccontextmanager
        async def _fake_short_session(_ws):
            yield db_session

        monkeypatch.setattr("app.realtime.classroom._open_short_lived_db_session", _fake_short_session)

        ws_s = _StubWebSocket()
        ws_t = _StubWebSocket()
        s_ctx = WSIdentityContext(
            user_id=student_id,
            institution_id=inst_1,
            role="student",
            is_platform_admin=False,
            correlation_id="corr-join-s",
            authenticated_at=datetime.now(UTC),
        )
        t_ctx = WSIdentityContext(
            user_id=teacher_id,
            institution_id=inst_1,
            role="teacher",
            is_platform_admin=False,
            correlation_id="corr-join-t",
            authenticated_at=datetime.now(UTC),
        )
        conn_s = await websocket_manager.connect(
            ws_s, correlation_id="corr-join-s", identity=s_ctx, send_welcome=False
        )
        conn_t = await websocket_manager.connect(
            ws_t, correlation_id="corr-join-t", identity=t_ctx, send_welcome=False
        )
        assert conn_s and conn_t

        # 1. Unauthorized section returns FORBIDDEN_CLASSROOM error frame
        ok_bad, fatal_bad, _ = await realtime_router._handle_inbound_text(
            conn_s,
            json.dumps({"version": 1, "type": "classroom.join", "payload": {"class_section": "12-Z"}}),
            "corr-join-s",
        )
        assert ok_bad is False
        assert fatal_bad is None

        # 2. Student joins 10-A -> receives classroom.joined + classroom.roster
        ok_join_s, _, _ = await realtime_router._handle_inbound_text(
            conn_s,
            json.dumps({"version": 1, "type": "classroom.join", "payload": {"class_section": "10-A"}}),
            "corr-join-s",
        )
        assert ok_join_s is True

        # 3. Teacher joins 10-A -> both receive classroom.roster with 2 members
        ok_join_t, _, _ = await realtime_router._handle_inbound_text(
            conn_t,
            json.dumps({"version": 1, "type": "classroom.join", "payload": {"class_section": "10-A"}}),
            "corr-join-t",
        )
        assert ok_join_t is True

        # 4. Teacher announces -> both receive classroom.announcement
        ok_ann, _, _ = await realtime_router._handle_inbound_text(
            conn_t,
            json.dumps(
                {
                    "version": 1,
                    "type": "classroom.announce",
                    "payload": {
                        "class_section": "10-A",
                        "title": "Quiz",
                        "message": "Chapter 4 quiz at 10 AM",
                    },
                }
            ),
            "corr-join-t",
        )
        assert ok_ann is True

        # 5. Student leaves 10-A -> student gets classroom.left, teacher gets classroom.roster (left)
        ok_leave, _, _ = await realtime_router._handle_inbound_text(
            conn_s,
            json.dumps({"version": 1, "type": "classroom.leave", "payload": {"class_section": "10-A"}}),
            "corr-join-s",
        )
        assert ok_leave is True
        await asyncio.sleep(0.08)

        s_types = [env["type"] for env in ws_s.decoded_envelopes()]
        t_types = [env["type"] for env in ws_t.decoded_envelopes()]
        assert "system.error" in s_types
        assert "classroom.joined" in s_types
        assert "classroom.announcement" in s_types
        assert "classroom.left" in s_types
        assert "classroom.roster" in t_types
        ann_env = next(e for e in ws_s.decoded_envelopes() if e["type"] == "classroom.announcement")
        assert ann_env["payload"]["posted_by"] == "Test Teacher"

        metrics_text = render_all_prometheus_metrics()
        assert 'eduintel_ws_classroom_events_total{event_type="classroom.announcement"}' in metrics_text

        await websocket_manager.disconnect(conn_s.connection_id)
        await websocket_manager.disconnect(conn_t.connection_id)
    finally:
        websocket_manager._pubsub_enabled_override = orig_pubsub
        await db_session.close()


@pytest.mark.asyncio
async def test_cross_worker_room_pubsub_and_redis_roster_ttl_cleanup():
    await redis_manager.initialize()
    inst_id = str(uuid.uuid4())
    u1 = str(uuid.uuid4())
    u2 = str(uuid.uuid4())
    room_id = "11-science"

    tracker = RedisRoomRosterTracker(ttl_seconds=30)
    mgr_a = WebSocketManager(
        worker_id="worker-room-a",
        pubsub_enabled=True,
        heartbeat_interval_seconds=60.0,
        room_roster=tracker,
    )
    mgr_b = WebSocketManager(
        worker_id="worker-room-b",
        pubsub_enabled=True,
        heartbeat_interval_seconds=60.0,
        room_roster=tracker,
    )
    mgr_a.start()
    mgr_b.start()
    assert await mgr_a.wait_for_pubsub_ready(timeout=3.0)
    assert await mgr_b.wait_for_pubsub_ready(timeout=3.0)

    ws_a = _StubWebSocket()
    ws_b = _StubWebSocket()
    conn_a = await mgr_a.connect(
        ws_a,
        correlation_id="corr-worker-a",
        user_id=u1,
        institution_id=inst_id,
        send_welcome=False,
    )
    conn_b = await mgr_b.connect(
        ws_b,
        correlation_id="corr-worker-b",
        user_id=u2,
        institution_id=inst_id,
        send_welcome=False,
    )
    assert conn_a and conn_b

    try:
        _, roster1 = await mgr_a.join_room(conn_a.connection_id, room_id, class_section="11-Science")
        assert len(roster1) == 1

        _, roster2 = await mgr_b.join_room(conn_b.connection_id, room_id, class_section="11-Science")
        assert {m["user_id"] for m in roster2} == {u1, u2}

        async with redis_manager.client_context() as client:
            assert await client.pttl(tracker.conns_key(inst_id, room_id)) > 0
            assert await client.pttl(tracker.meta_key(inst_id, room_id)) > 0

        await mgr_a.send_to_room(
            inst_id,
            room_id,
            build_classroom_announcement_envelope(
                institution_id=inst_id,
                class_section="11-Science",
                message="Cross-pod lab notice",
                posted_by="Lab Instructor",
                posted_by_role="teacher",
            ),
        )
        for _ in range(40):
            if any(e["type"] == "classroom.announcement" for e in ws_b.decoded_envelopes()):
                break
            await asyncio.sleep(0.05)

        assert any(
            e["type"] == "classroom.announcement"
            and e["payload"]["message"] == "Cross-pod lab notice"
            for e in ws_b.decoded_envelopes()
        )

        await mgr_a.disconnect(conn_a.connection_id, reason="client_close")
        for _ in range(40):
            if any(
                e["type"] == "classroom.roster" and e["payload"]["action"] == "left"
                for e in ws_b.decoded_envelopes()
            ):
                break
            await asyncio.sleep(0.05)

        left_events = [
            e
            for e in ws_b.decoded_envelopes()
            if e["type"] == "classroom.roster" and e["payload"]["action"] == "left"
        ]
        assert len(left_events) >= 1
        assert left_events[-1]["payload"]["user_id"] == u1

        await mgr_b.disconnect(conn_b.connection_id, reason="client_close")
        async with redis_manager.client_context() as client:
            assert await client.exists(tracker.conns_key(inst_id, room_id)) == 0
            assert await client.exists(tracker.meta_key(inst_id, room_id)) == 0
    finally:
        await mgr_a.shutdown(timeout=1.0)
        await mgr_b.shutdown(timeout=1.0)


@pytest.mark.asyncio
async def test_rag_worker_and_job_status_post_commit_push(db_connection, monkeypatch):
    await redis_manager.initialize()
    inst_id = PILOT_INSTITUTION_UUID
    tok_teacher = await _provision_user(db_connection, role="teacher", institution_id=inst_id)
    teacher_id = uuid.UUID(decode_access_token(tok_teacher)["sub"])

    pushed_events: list[tuple[str, str | None, WSEnvelope]] = []

    async def _capture_user_event(
        *,
        user_id: str,
        institution_id: str | None,
        envelope: WSEnvelope,
        origin_worker_id: str = "",
    ):
        pushed_events.append((user_id, institution_id, envelope))
        return True

    monkeypatch.setattr("app.rag.jobs.publish_user_event", _capture_user_event)
    monkeypatch.setattr("app.jobs.worker.publish_user_event", _capture_user_event)

    db_session = _new_savepoint_session(db_connection)
    try:
        await db_session.execute(
            text("SELECT set_config('app.current_institution_id', :inst_id, true)"),
            {"inst_id": str(inst_id)},
        )
        material = StudyMaterial(
            institution_id=inst_id,
            teacher_id=teacher_id,
            subject="CHEMISTRY",
            title="Organic Synthesis",
            file_path="/tmp/nonexistent-unused.pdf",
            original_filename="organic_synthesis.pdf",
            extracted_text="Resonance stabilization lowers activation energy.",
            extraction_method="pdf_text",
            ingestion_status="QUEUED",
        )
        db_session.add(material)
        await db_session.flush()

        monkeypatch.setattr(
            "app.rag.jobs.ingest_study_material",
            lambda **kwargs: {
                "ingested": True,
                "chunk_count": 3,
                "material_id": kwargs["material_id"],
            },
        )

        ctx = JobExecutionContext(
            job_id=uuid.uuid4(),
            institution_id=inst_id,
            job_type="rag.ingest_study_material",
            payload={"material_id": str(material.id), "content_type": "application/pdf"},
            attempt_number=1,
            attempt_id=uuid.uuid4(),
            worker_id="test-rag-worker",
            db=db_session,
            session_factory=None,
        )
        res = await handle_rag_ingest_study_material(ctx)
        assert res["ingested"] is True
        assert material.ingestion_status == "COMPLETED"

        rag_events = [
            env
            for uid, iid, env in pushed_events
            if uid == str(teacher_id) and iid == str(inst_id) and env.type == "rag.progress"
        ]
        assert [e.payload["status"] for e in rag_events] == ["PROCESSING", "COMPLETED"]
        assert rag_events[0].payload["stage"] == "extracting"
        assert rag_events[1].payload["stage"] == "indexed"
        assert rag_events[1].payload["chunk_count"] == 3

        async def _failing_publish(**kwargs):
            raise RuntimeError("Redis temporarily offline")

        monkeypatch.setattr("app.rag.jobs.publish_user_event", _failing_publish)
        res_failsoft = await handle_rag_ingest_study_material(ctx)
        assert res_failsoft["ingested"] is True

        monkeypatch.setattr("app.jobs.worker.publish_user_event", _capture_user_event)
        if "test.ws_notify_noop" not in {name for name in job_registry._definitions}:
            async def _noop_handler(_c):
                return {"ok": True}

            job_registry.register("test.ws_notify_noop", _noop_handler, max_attempts=2)
        job = await enqueue_job(
            db_session,
            institution_id=inst_id,
            job_type="test.ws_notify_noop",
            payload={"sample": 1},
            created_by_user_id=teacher_id,
        )
        assert job.payload["_notify_user_id"] == str(teacher_id)
        claimed = ClaimedJobRecord(
            job_id=job.id,
            institution_id=inst_id,
            job_type="test.ws_notify_noop",
            payload=job.payload,
            attempt_number=1,
            attempt_id=uuid.uuid4(),
        )
        await _emit_job_status_event(
            claimed=claimed, worker_id="test-w1", status_value="COMPLETED"
        )
        job_events = [
            env
            for uid, iid, env in pushed_events
            if uid == str(teacher_id) and iid == str(inst_id) and env.type == "job.status"
        ]
        assert len(job_events) == 1
        assert job_events[0].payload["job_id"] == str(job.id)
        assert job_events[0].payload["status"] == "COMPLETED"
    finally:
        await db_session.close()


@pytest.mark.asyncio
async def test_announcement_http_post_triggers_institution_ws_push(
    client,
    db_connection,
    monkeypatch,
):
    inst_id = PILOT_INSTITUTION_UUID
    token = await _provision_user(db_connection, role="admin", institution_id=inst_id)

    published: list[tuple[str, WSEnvelope]] = []

    async def _fake_pub(*, institution_id: str, envelope: WSEnvelope, origin_worker_id: str = ""):
        published.append((institution_id, envelope))
        return True

    monkeypatch.setattr("app.announcements.router.publish_institution_event", _fake_pub)

    resp = await client.post(
        "/announcements/",
        json={"title": "Annual Science Fair", "body": "Projects due this Friday."},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 201, resp.text
    assert len(published) == 1
    inst_str, env = published[0]
    assert inst_str == str(inst_id)
    assert env.type == WSEventType.CLASSROOM_ANNOUNCEMENT
    assert env.payload["title"] == "Annual Science Fair"
    assert env.payload["message"] == "Projects due this Friday."
    assert env.payload["posted_by"] == "Test Admin"
    assert env.payload["class_section"] is None
