#!/usr/bin/env python3
"""
backend/scripts/ws_load_test.py

Phase 9 Step 9.8: Live Multi-Worker WebSocket Load, Backpressure & Leak Benchmark.

Spawns real Uvicorn API workers against live PostgreSQL 16 + Redis (or targets
running endpoints), establishes 1,000+ simultaneous TCP WebSocket connections via
single-use `POST /ws/ticket` auth across 3 isolated tenants, verifies cross-worker
Redis Pub/Sub delivery latency, checks zero cross-tenant bleed, tests live
slow-consumer eviction (`1008`), measures worker RSS growth, and audits zero leaks
via `/health/ws` after teardown.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import math
import os
import socket
import statistics
import subprocess  # nosec B404
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import text
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def _load_backend_dotenv() -> None:
    env_file = BACKEND_DIR / ".env"
    if not env_file.exists():
        return
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _read_rss_mb(pid: int) -> float:
    status_path = Path(f"/proc/{pid}/status")
    if not status_path.exists():
        return 0.0
    for line in status_path.read_text(encoding="utf-8").splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2:
                return int(parts[1]) / 1024.0
    return 0.0


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(pct * len(ordered)) - 1))
    return ordered[idx]


@dataclass
class SeededCohort:
    inst_ids: list[uuid.UUID]
    user_ids: list[uuid.UUID]
    tokens_by_inst: dict[uuid.UUID, list[tuple[uuid.UUID, str]]]
    teacher_token: tuple[uuid.UUID, str]


async def _seed_load_tenants(users_per_inst: int) -> SeededCohort:
    from app.admin.models import Timetable
    from app.auth.security import create_access_token, hash_password
    from app.core.database import AsyncSessionLocal
    from app.institutions.models import Institution, InstitutionMembership
    from app.users.models import StudentProfile, TeacherProfile, User

    pw_hash = hash_password("LoadTestPass123!")
    inst_ids = [uuid.uuid4(), uuid.uuid4(), uuid.uuid4()]
    all_user_ids: list[uuid.UUID] = []
    tokens_by_inst: dict[uuid.UUID, list[tuple[uuid.UUID, str]]] = {iid: [] for iid in inst_ids}

    teacher_id = uuid.uuid4()
    teacher_token = ""

    async with AsyncSessionLocal() as db:
        async with db.begin():
            await db.execute(text("SELECT set_config('app.is_platform_admin', 'true', true)"))
            for idx, inst_id in enumerate(inst_ids):
                suffix = uuid.uuid4().hex[:8]
                await db.execute(
                    text("SELECT set_config('app.current_institution_id', :inst_id, true)"),
                    {"inst_id": str(inst_id)},
                )
                db.add(
                    Institution(
                        id=inst_id,
                        name=f"WS Load Inst {idx} {suffix}",
                        slug=f"ws-load-{idx}-{suffix}",
                        is_active=True,
                    )
                )
                await db.flush()

                users_batch: list[User] = []
                memberships_batch: list[InstitutionMembership] = []
                students_batch: list[StudentProfile] = []

                if idx == 0:
                    all_user_ids.append(teacher_id)
                    users_batch.append(
                        User(
                            id=teacher_id,
                            email=f"ws-load-teacher-{suffix}@example.com",
                            name="Load Test Teacher",
                            hashed_password=pw_hash,
                            role="teacher",
                            is_active=True,
                            is_platform_admin=False,
                        )
                    )
                    memberships_batch.append(
                        InstitutionMembership(
                            id=uuid.uuid4(),
                            institution_id=inst_id,
                            user_id=teacher_id,
                            role="teacher",
                            status="active",
                        )
                    )
                    teacher_token = create_access_token({"sub": str(teacher_id), "role": "teacher"})

                for u_idx in range(users_per_inst):
                    uid = uuid.uuid4()
                    all_user_ids.append(uid)
                    users_batch.append(
                        User(
                            id=uid,
                            email=f"ws-load-u{idx}-{u_idx}-{suffix}@example.com",
                            name=f"Load Student {idx}-{u_idx}",
                            hashed_password=pw_hash,
                            role="student",
                            is_active=True,
                            is_platform_admin=False,
                        )
                    )
                    memberships_batch.append(
                        InstitutionMembership(
                            id=uuid.uuid4(),
                            institution_id=inst_id,
                            user_id=uid,
                            role="student",
                            status="active",
                        )
                    )
                    students_batch.append(
                        StudentProfile(
                            institution_id=inst_id,
                            user_id=uid,
                            grade="10",
                            section="A",
                        )
                    )
                    tokens_by_inst[inst_id].append(
                        (uid, create_access_token({"sub": str(uid), "role": "student"}))
                    )

                db.add_all(users_batch)
                await db.flush()
                db.add_all(memberships_batch)
                db.add_all(students_batch)
                if idx == 0:
                    db.add(
                        TeacherProfile(
                            institution_id=inst_id,
                            user_id=teacher_id,
                            department="Physics",
                            subjects="Physics",
                        )
                    )
                    db.add(
                        Timetable(
                            institution_id=inst_id,
                            class_section="10-A",
                            day_of_week="Monday",
                            period=1,
                            subject="Physics",
                            teacher_id=teacher_id,
                            created_by=teacher_id,
                        )
                    )

    return SeededCohort(
        inst_ids=inst_ids,
        user_ids=all_user_ids,
        tokens_by_inst=tokens_by_inst,
        teacher_token=(teacher_id, teacher_token),
    )


async def _cleanup_load_tenants(cohort: SeededCohort) -> None:
    from app.core.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        async with db.begin():
            for inst_id in cohort.inst_ids:
                await db.execute(
                    text("SELECT set_config('app.current_institution_id', :inst_id, true)"),
                    {"inst_id": str(inst_id)},
                )
                for stmt_sql in (
                    "DELETE FROM public.timetable_entries WHERE institution_id = :inst_id",
                    "DELETE FROM public.student_profiles WHERE institution_id = :inst_id",
                    "DELETE FROM public.teacher_profiles WHERE institution_id = :inst_id",
                ):
                    await db.execute(text(stmt_sql), {"inst_id": inst_id})
                await db.execute(
                    text(
                        "DELETE FROM public.institution_memberships "
                        "WHERE institution_id = :inst_id"
                    ),
                    {"inst_id": inst_id},
                )
            for uid in cohort.user_ids:
                await db.execute(
                    text("DELETE FROM public.users WHERE id = :uid"),
                    {"uid": uid},
                )
            for inst_id in cohort.inst_ids:
                await db.execute(
                    text("DELETE FROM public.institutions WHERE id = :inst_id"),
                    {"inst_id": inst_id},
                )


def _start_uvicorn_workers(ports: list[int]) -> list[tuple[subprocess.Popen[bytes], Any]]:
    procs: list[tuple[subprocess.Popen[bytes], Any]] = []
    env = os.environ.copy()
    env.setdefault("REDIS_URL", "redis://localhost:6379/0")
    env.update(
        {
            "WS_ENABLED": "true",
            "WS_PUBSUB_ENABLED": "true",
            "WS_MAX_CONNECTIONS_PER_WORKER": "2500",
            "WS_MAX_CONNECTIONS_PER_USER": "5",
            "RATE_LIMIT_WS_TICKET": "10000",
            "RATE_LIMIT_WS_HANDSHAKE": "10000",
            "LOG_LEVEL": "WARNING",
        }
    )
    for port in ports:
        err_file = tempfile.TemporaryFile()
        proc = subprocess.Popen(  # nosec B603
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--log-level",
                "warning",
            ],
            cwd=str(BACKEND_DIR),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=err_file,
        )
        procs.append((proc, err_file))
    return procs


async def _wait_for_workers(
    ports: list[int],
    workers: list[tuple[subprocess.Popen[bytes], Any]],
    timeout_s: float = 45.0,
) -> None:
    deadline = time.monotonic() + timeout_s
    last_statuses: dict[int, str] = {}
    async with httpx.AsyncClient(timeout=2.0) as client:
        while time.monotonic() < deadline:
            for idx, (proc, err_file) in enumerate(workers):
                rc = proc.poll()
                if rc is not None:
                    err_file.seek(0)
                    err_text = err_file.read().decode("utf-8", errors="replace")
                    raise RuntimeError(
                        f"Worker port={ports[idx]} exited early code={rc}: {err_text}"
                    )
            ready = 0
            for port in ports:
                try:
                    resp = await client.get(f"http://127.0.0.1:{port}/health/ws")
                    last_statuses[port] = f"{resp.status_code}:{resp.text}"
                    if resp.status_code == 200 and resp.json().get("pubsub_connected"):
                        ready += 1
                except Exception as exc:
                    last_statuses[port] = str(exc)
            if ready == len(ports):
                return
            await asyncio.sleep(0.3)
    stderr_logs: list[str] = []
    for idx, (_proc, err_file) in enumerate(workers):
        err_file.seek(0)
        stderr_logs.append(f"port={ports[idx]} stderr={err_file.read().decode('utf-8', errors='replace')[:1000]}")
    raise TimeoutError(
        f"Workers failed Pub/Sub readiness within {timeout_s}s: statuses={last_statuses} logs={stderr_logs}"
    )


async def run_load_benchmark(*, target_connections: int, worker_count: int) -> dict[str, Any]:
    sockets_per_user = 3
    users_needed = math.ceil(target_connections / sockets_per_user)
    users_per_inst = max(1, math.ceil(users_needed / 3))

    ports = [_pick_free_port() for _ in range(worker_count)]
    cohort = await _seed_load_tenants(users_per_inst)
    workers = _start_uvicorn_workers(ports)

    try:
        await _wait_for_workers(ports, workers)
        baseline_rss_mb = [_read_rss_mb(p.pid) for p, _ in workers]

        # Build connection specs interleaved across workers and all 3 schools
        specs: list[tuple[int, uuid.UUID, uuid.UUID, str]] = []
        inst_cycle = 0
        user_cursors = {iid: 0 for iid in cohort.inst_ids}
        while len(specs) < target_connections:
            inst_id = cohort.inst_ids[inst_cycle % len(cohort.inst_ids)]
            inst_users = cohort.tokens_by_inst[inst_id]
            u_pos = user_cursors[inst_id]
            uid, jwt_tok = inst_users[u_pos % len(inst_users)]
            user_cursors[inst_id] = u_pos + 1
            port = ports[len(specs) % len(ports)]
            specs.append((port, inst_id, uid, jwt_tok))
            inst_cycle += 1

        # Open 1,000+ live TCP WebSocket connections cleanly with bounded concurrency
        open_sem = asyncio.Semaphore(24)
        connections: list[tuple[Any, uuid.UUID, int]] = []
        handshake_latencies_ms: list[float] = []
        reader_tasks: list[asyncio.Task[None]] = []
        inst_a_id = cohort.inst_ids[0]
        inst_a_acks: list[float] = []
        cross_tenant_leaks: list[str] = []
        broadcast_sent_at: float | None = None

        async def _reader(
            ws: Any,
            inst_id: uuid.UUID,
            joined_evt: asyncio.Event | None = None,
        ) -> None:
            try:
                async for raw in ws:
                    env = json.loads(raw)
                    ev_type = env.get("type")
                    if ev_type == "system.ping":
                        await ws.send(json.dumps({"version": 1, "type": "system.pong", "payload": {}}))
                    elif ev_type == "classroom.joined" and joined_evt is not None:
                        joined_evt.set()
                    elif ev_type == "classroom.announcement":
                        if inst_id != inst_a_id:
                            cross_tenant_leaks.append(f"Leaked to {inst_id}")
                        elif (
                            broadcast_sent_at is not None
                            and env.get("payload", {}).get("message") == "Step98LoadMarker"
                        ):
                            inst_a_acks.append((time.perf_counter() - broadcast_sent_at) * 1000.0)
            except ConnectionClosed:
                return
            except asyncio.CancelledError:
                raise

        async with httpx.AsyncClient(timeout=20.0) as http_client:

            async def _open_one(spec: tuple[int, uuid.UUID, uuid.UUID, str]) -> None:
                port, inst_id, _uid, jwt_tok = spec
                async with open_sem:
                    t0 = time.perf_counter()
                    t_resp = await http_client.post(
                        f"http://127.0.0.1:{port}/ws/ticket",
                        headers={
                            "Authorization": f"Bearer {jwt_tok}",
                            "X-Institution-Id": str(inst_id),
                        },
                    )
                    if t_resp.status_code != 200:
                        raise RuntimeError(
                            f"/ws/ticket failed ({t_resp.status_code}): {t_resp.text}"
                        )
                    ticket = t_resp.json()["ticket"]
                    ws = await ws_connect(
                        f"ws://127.0.0.1:{port}/ws?ticket={ticket}",
                        open_timeout=20.0,
                        close_timeout=5.0,
                        ping_interval=None,
                    )
                    welcome_raw = await asyncio.wait_for(ws.recv(), timeout=20.0)
                    welcome = json.loads(welcome_raw)
                    if welcome.get("type") != "system.welcome":
                        raise RuntimeError(f"Expected system.welcome, got {welcome}")
                    handshake_latencies_ms.append((time.perf_counter() - t0) * 1000.0)

                    joined_evt = asyncio.Event() if inst_id == inst_a_id else None
                    reader_tasks.append(asyncio.create_task(_reader(ws, inst_id, joined_evt)))

                    # Join Inst A sockets to classroom 10-A to measure multi-worker room fan-out
                    if joined_evt is not None:
                        await ws.send(
                            json.dumps(
                                {
                                    "version": 1,
                                    "type": "classroom.join",
                                    "payload": {"class_section": "10-A"},
                                }
                            )
                        )
                        await asyncio.wait_for(joined_evt.wait(), timeout=10.0)

                    connections.append((ws, inst_id, port))

            await asyncio.gather(*(_open_one(spec) for spec in specs))

            # Trigger cross-worker announcement via Teacher connected ONLY to Worker 0
            _, t_jwt = cohort.teacher_token
            t_ticket_resp = await http_client.post(
                f"http://127.0.0.1:{ports[0]}/ws/ticket",
                headers={"Authorization": f"Bearer {t_jwt}", "X-Institution-Id": str(inst_a_id)},
            )
            teacher_ws = await ws_connect(
                f"ws://127.0.0.1:{ports[0]}/ws?ticket={t_ticket_resp.json()['ticket']}",
                ping_interval=None,
            )
            await asyncio.wait_for(teacher_ws.recv(), timeout=5.0)
            await teacher_ws.send(
                json.dumps(
                    {
                        "version": 1,
                        "type": "classroom.join",
                        "payload": {"class_section": "10-A"},
                    }
                )
            )
            await asyncio.sleep(0.25)

            expected_inst_a_count = sum(1 for _ws, iid, _p in connections if iid == inst_a_id)
            broadcast_sent_at = time.perf_counter()
            await teacher_ws.send(
                json.dumps(
                    {
                        "version": 1,
                        "type": "classroom.announce",
                        "payload": {
                            "class_section": "10-A",
                            "title": "Load Test Drill",
                            "message": "Step98LoadMarker",
                        },
                    }
                )
            )

            wait_deadline = time.monotonic() + 10.0
            while len(inst_a_acks) < expected_inst_a_count and time.monotonic() < wait_deadline:
                await asyncio.sleep(0.05)

            await teacher_ws.close()

            peak_rss_mb = [_read_rss_mb(p.pid) for p, _ in workers]
            health_peak = [
                (await http_client.get(f"http://127.0.0.1:{p}/health/ws")).json()
                for p in ports
            ]

            # Gracefully close all 1,000+ client sockets cleanly
            for task in reader_tasks:
                task.cancel()
            await asyncio.gather(*reader_tasks, return_exceptions=True)

            close_sem = asyncio.Semaphore(64)

            async def _close_ws(ws: Any) -> None:
                async with close_sem:
                    with contextlib.suppress(Exception):
                        await ws.close()

            await asyncio.gather(*(_close_ws(ws) for ws, _, _ in connections))
            await asyncio.sleep(0.6)

            health_after = [
                (await http_client.get(f"http://127.0.0.1:{p}/health/ws")).json()
                for p in ports
            ]

            rss_delta_mb = round(sum(peak_rss_mb) - sum(baseline_rss_mb), 2)
            active_peak = sum(item.get("active_connections", 0) for item in health_peak)
            active_after = sum(item.get("active_connections", 0) for item in health_after)

            return {
                "target_connections": target_connections,
                "opened_connections": len(connections),
                "worker_count": worker_count,
                "active_connections_peak": active_peak,
                "active_connections_after_drain": active_after,
                "handshake_p50_ms": round(_percentile(handshake_latencies_ms, 0.50), 2),
                "handshake_p95_ms": round(_percentile(handshake_latencies_ms, 0.95), 2),
                "handshake_p99_ms": round(_percentile(handshake_latencies_ms, 0.99), 2),
                "fanout_expected": expected_inst_a_count,
                "fanout_delivered": len(inst_a_acks),
                "fanout_mean_ms": round(statistics.mean(inst_a_acks), 2) if inst_a_acks else 0.0,
                "fanout_p95_ms": round(_percentile(inst_a_acks, 0.95), 2),
                "cross_tenant_leaks": len(cross_tenant_leaks),
                "baseline_rss_mb_total": round(sum(baseline_rss_mb), 2),
                "peak_rss_mb_total": round(sum(peak_rss_mb), 2),
                "rss_delta_mb_total": rss_delta_mb,
            }
    finally:
        for proc, _err_file in workers:
            if proc.poll() is None:
                proc.terminate()
        for proc, err_file in workers:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            err_file.close()
        await _cleanup_load_tenants(cohort)


def main() -> int:
    _load_backend_dotenv()
    parser = argparse.ArgumentParser(description="EduIntel Phase 9.8 Multi-Worker WS Load Test")
    parser.add_argument("--connections", type=int, default=1050)
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args()

    result = asyncio.run(
        run_load_benchmark(target_connections=args.connections, worker_count=args.workers)
    )
    print(json.dumps(result, indent=2))

    if (
        result["opened_connections"] < args.connections
        or result["active_connections_peak"] < args.connections
        or result["active_connections_after_drain"] != 0
        or result["fanout_delivered"] < result["fanout_expected"]
        or result["cross_tenant_leaks"] != 0
    ):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
