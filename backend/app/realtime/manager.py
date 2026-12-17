"""
backend/app/realtime/manager.py

Phase 9 Steps 9.1–9.3: Multi-Worker WebSocket Connection Lifecycle Manager,
Redis Pub/Sub Cross-Pod Relay, and TTL-Bounded Distributed Presence Coordination.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Iterable
from typing import TYPE_CHECKING

from fastapi import WebSocket
from opentelemetry import context as otel_context
from pydantic import ValidationError

if TYPE_CHECKING:
    from app.realtime.auth import WSIdentityContext

from app.core.config import settings
from app.observability.metrics import (
    record_ws_connection,
    record_ws_disconnect,
    record_ws_heartbeat_timeout,
    set_ws_active_connections,
)
from app.observability.otel import extract_trace_context, inject_trace_context
from app.realtime.connection import ManagedConnection
from app.realtime.presence import RedisPresenceTracker, RedisRoomRosterTracker
from app.realtime.pubsub import (
    PubSubDispatchMessage,
    RedisPubSubRelay,
    build_global_ws_channel,
    build_tenant_ws_channel,
)
from app.realtime.schemas import (
    WSCloseCode,
    WSEnvelope,
    build_classroom_roster_envelope,
    build_closing_envelope,
    build_ping_envelope,
    build_welcome_envelope,
)

logger = logging.getLogger("app.realtime.manager")


class WebSocketManager:
    """
    Tracks active WebSocket connections on an API worker and coordinates
    cross-worker fan-out, cluster presence, and remote revocation via Redis:
    - Non-blocking lock discipline (never awaits network or Redis I/O under `_lock`)
    - Global worker and cluster-wide per-user connection caps
    - Periodic `system.ping` heartbeat, stale zombie eviction, and Redis presence renewal
    - Graceful shutdown draining (`1001 Going Away`) and Pub/Sub listener teardown
    """

    def __init__(
        self,
        *,
        heartbeat_interval_seconds: float | None = None,
        heartbeat_timeout_seconds: float | None = None,
        max_connections_per_user: int | None = None,
        max_connections_per_worker: int | None = None,
        outbound_queue_size: int | None = None,
        pubsub_enabled: bool | None = None,
        worker_id: str | None = None,
        pubsub: RedisPubSubRelay | None = None,
        presence: RedisPresenceTracker | None = None,
        room_roster: RedisRoomRosterTracker | None = None,
    ) -> None:
        self._lock = asyncio.Lock()
        self._connections: dict[str, ManagedConnection] = {}
        self._user_connections: dict[str, set[str]] = {}
        self._institution_connections: dict[str, set[str]] = {}
        self._room_connections: dict[tuple[str, str], set[str]] = {}
        self._room_labels: dict[tuple[str, str], str] = {}
        self._draining: bool = False
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._slow_consumer_tasks: set[asyncio.Task[None]] = set()

        self._heartbeat_interval = heartbeat_interval_seconds
        self._heartbeat_timeout = heartbeat_timeout_seconds
        self._max_per_user = max_connections_per_user
        self._max_per_worker = max_connections_per_worker
        self._outbound_queue_size = outbound_queue_size
        self._pubsub_enabled_override = pubsub_enabled

        self._pubsub = pubsub or RedisPubSubRelay(worker_id=worker_id)
        self._presence = presence or RedisPresenceTracker()
        self._room_roster = room_roster or RedisRoomRosterTracker()

    @property
    def worker_id(self) -> str:
        return self._pubsub.worker_id

    @property
    def pubsub_enabled(self) -> bool:
        if self._pubsub_enabled_override is not None:
            return self._pubsub_enabled_override
        return bool(getattr(settings, "WS_PUBSUB_ENABLED", True))

    @property
    def heartbeat_interval_seconds(self) -> float:
        return (
            self._heartbeat_interval
            if self._heartbeat_interval is not None
            else settings.WS_HEARTBEAT_INTERVAL_SECONDS
        )

    @property
    def heartbeat_timeout_seconds(self) -> float:
        return (
            self._heartbeat_timeout
            if self._heartbeat_timeout is not None
            else settings.WS_HEARTBEAT_TIMEOUT_SECONDS
        )

    @property
    def max_connections_per_user(self) -> int:
        return (
            self._max_per_user
            if self._max_per_user is not None
            else settings.WS_MAX_CONNECTIONS_PER_USER
        )

    @property
    def max_connections_per_worker(self) -> int:
        return (
            self._max_per_worker
            if self._max_per_worker is not None
            else settings.WS_MAX_CONNECTIONS_PER_WORKER
        )

    @property
    def is_draining(self) -> bool:
        return self._draining

    @property
    def active_count(self) -> int:
        return len(self._connections)

    def start(self) -> None:
        """Starts periodic heartbeat supervisor and dedicated Redis Pub/Sub relay."""
        self._draining = False
        if self._heartbeat_task is None or self._heartbeat_task.done():
            self._heartbeat_task = asyncio.create_task(
                self._heartbeat_loop(),
                name="ws-heartbeat-supervisor",
            )
        if self.pubsub_enabled:
            self._pubsub.start(self._handle_pubsub_dispatch)

    async def wait_for_pubsub_ready(self, timeout: float = 2.0) -> bool:
        if not self.pubsub_enabled:
            return False
        return await self._pubsub.wait_until_connected(timeout=timeout)

    async def _heartbeat_loop(self) -> None:
        interval = max(0.05, self.heartbeat_interval_seconds)
        try:
            while not self._draining:
                await asyncio.sleep(interval)
                if self._draining:
                    break
                await self.run_heartbeat_sweep()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("WebSocket heartbeat loop crashed unexpectedly: %s", exc)

    async def run_heartbeat_sweep(self, *, now_monotonic: float | None = None) -> tuple[int, int]:
        """
        Single deterministic pass over active sockets:
        1. Evicts stale sockets exceeding `heartbeat_timeout_seconds` with `4000`.
        2. Dispatches `system.ping` to remaining sockets and renews Redis presence TTLs.
        Returns `(pings_sent, timed_out_count)`.
        """
        now = now_monotonic if now_monotonic is not None else time.monotonic()
        timeout = self.heartbeat_timeout_seconds

        async with self._lock:
            snapshot = list(self._connections.values())

        stale: list[ManagedConnection] = []
        healthy: list[ManagedConnection] = []
        for conn in snapshot:
            if conn.is_closed:
                continue
            if (now - conn.last_seen_monotonic) > timeout:
                stale.append(conn)
            else:
                healthy.append(conn)

        if stale:
            evict_sem = asyncio.Semaphore(32)

            async def _close_stale(target: ManagedConnection) -> None:
                async with evict_sem:
                    record_ws_heartbeat_timeout()
                    await self.close_connection(
                        target.connection_id,
                        code=WSCloseCode.HEARTBEAT_TIMEOUT,
                        close_reason="Heartbeat timeout",
                        metric_reason="heartbeat_timeout",
                    )

            await asyncio.gather(
                *(_close_stale(conn) for conn in stale),
                return_exceptions=True,
            )

        pings_sent = 0
        renew_entries: list[tuple[str, str, str, str]] = []
        room_renew_entries: list[tuple[str, str, str, str, str, str]] = []
        for conn in healthy:
            if self._enqueue_or_trip_slow_consumer(
                conn,
                build_ping_envelope(correlation_id=conn.correlation_id),
            ):
                pings_sent += 1
            if conn.institution_id and conn.user_id:
                renew_entries.append(
                    (conn.institution_id, conn.user_id, self.worker_id, conn.connection_id)
                )
                role = conn.identity.role if conn.identity is not None else "student"
                for inst_id, room_id in list(conn.rooms):
                    room_renew_entries.append(
                        (inst_id, room_id, self.worker_id, conn.connection_id, conn.user_id, role)
                    )

        if renew_entries and self.pubsub_enabled:
            await self._presence.renew_connections(renew_entries)
        if room_renew_entries and self.pubsub_enabled:
            await self._room_roster.renew_rooms(room_renew_entries)

        return pings_sent, len(stale)

    async def connect(
        self,
        websocket: WebSocket,
        *,
        correlation_id: str,
        user_id: str | None = None,
        institution_id: str | None = None,
        identity: WSIdentityContext | None = None,
        send_welcome: bool = True,
    ) -> ManagedConnection | None:
        """
        Performs admission checks, accepts the WebSocket, registers it in O(1) indexes,
        enforces local & cluster-wide per-user tab eviction outside `_lock`, and
        emits `system.welcome`.
        """
        effective_user_id = str(identity.user_id) if identity is not None else user_id
        effective_inst_id = str(identity.institution_id) if identity is not None else institution_id

        async with self._lock:
            if self._draining:
                reject_code = WSCloseCode.GOING_AWAY
                reject_reason = "Server shutting down"
                reject_outcome = "rejected_draining"
            elif len(self._connections) >= self.max_connections_per_worker:
                reject_code = WSCloseCode.TRY_AGAIN_LATER
                reject_reason = "Worker connection capacity reached"
                reject_outcome = "rejected_capacity"
            else:
                reject_code = None
                reject_reason = ""
                reject_outcome = ""

        if reject_code is not None:
            record_ws_connection(reject_outcome)
            with contextlib.suppress(Exception):
                await websocket.close(code=int(reject_code), reason=reject_reason)
            return None

        await websocket.accept()

        conn = ManagedConnection(
            websocket,
            correlation_id=correlation_id,
            user_id=effective_user_id,
            institution_id=effective_inst_id,
            identity=identity,
            queue_size=self._outbound_queue_size,
            on_writer_failure=self._handle_writer_failure,
        )

        evicted_conns: list[ManagedConnection] = []
        over_worker_limit = False

        async with self._lock:
            if self._draining or len(self._connections) >= self.max_connections_per_worker:
                over_worker_limit = True
            else:
                if effective_user_id:
                    existing_ids = self._user_connections.setdefault(effective_user_id, set())
                    while len(existing_ids) >= self.max_connections_per_user:
                        oldest = min(
                            (self._connections[cid] for cid in existing_ids if cid in self._connections),
                            key=lambda item: item.connected_monotonic,
                            default=None,
                        )
                        if oldest is None:
                            break
                        self._remove_locked(oldest.connection_id)
                        evicted_conns.append(oldest)
                    self._user_connections.setdefault(effective_user_id, set()).add(
                        conn.connection_id
                    )

                self._connections[conn.connection_id] = conn
                if effective_inst_id:
                    self._institution_connections.setdefault(effective_inst_id, set()).add(
                        conn.connection_id
                    )
                if send_welcome:
                    # Enqueue system.welcome atomically before exposing conn so heartbeat pings
                    # or institution broadcasts can never leapfrog frame #0 during Redis presence I/O.
                    conn.try_enqueue(
                        build_welcome_envelope(
                            connection_id=conn.connection_id,
                            heartbeat_interval_seconds=self.heartbeat_interval_seconds,
                            heartbeat_timeout_seconds=self.heartbeat_timeout_seconds,
                            correlation_id=correlation_id,
                            role=identity.role if identity is not None else None,
                            institution_id=effective_inst_id,
                        )
                    )
                set_ws_active_connections(len(self._connections))

        if over_worker_limit:
            record_ws_connection("rejected_capacity")
            await conn.close(code=WSCloseCode.TRY_AGAIN_LATER, reason="Worker capacity reached")
            return None

        for evicted in evicted_conns:
            await self._cleanup_presence(evicted)
            record_ws_disconnect("capacity_evicted")
            with contextlib.suppress(Exception):
                await evicted.close(
                    code=WSCloseCode.CONNECTION_LIMIT_EXCEEDED,
                    reason="Superseded by newer connection",
                )

        if self.pubsub_enabled and effective_inst_id and effective_user_id:
            remote_evicted = await self._presence.register_connection(
                institution_id=effective_inst_id,
                user_id=effective_user_id,
                worker_id=self.worker_id,
                connection_id=conn.connection_id,
                max_per_user=self.max_connections_per_user,
            )
            for evict_worker_id, evict_conn_id in remote_evicted:
                if evict_conn_id == conn.connection_id:
                    continue
                if evict_worker_id == self.worker_id:
                    await self.close_connection(
                        evict_conn_id,
                        code=WSCloseCode.CONNECTION_LIMIT_EXCEEDED,
                        close_reason="Superseded by newer connection",
                        metric_reason="capacity_evicted",
                    )
                else:
                    await self._pubsub.publish(
                        build_global_ws_channel(),
                        PubSubDispatchMessage(
                            scope="control",
                            origin_worker_id=self.worker_id,
                            target_institution_id=effective_inst_id,
                            target_user_id=effective_user_id,
                            target_connection_id=evict_conn_id,
                            control_action="evict_connection",
                            close_code=int(WSCloseCode.CONNECTION_LIMIT_EXCEEDED),
                            reason="Superseded by newer connection",
                            telemetry=inject_trace_context(correlation_id=correlation_id),
                        ),
                    )

        conn.start_writer()
        record_ws_connection("accepted")
        return conn

    async def _cleanup_presence(
        self,
        conn: ManagedConnection,
        *,
        joined_rooms: list[tuple[str, str, str]] | None = None,
        notify_rooms: bool = False,
    ) -> None:
        if self.pubsub_enabled and conn.institution_id and conn.user_id:
            await self._presence.remove_connection(
                institution_id=conn.institution_id,
                user_id=conn.user_id,
                worker_id=self.worker_id,
                connection_id=conn.connection_id,
            )

        for inst_id, room_id, class_section in joined_rooms or ():
            redis_members: list[dict[str, str]] | None = None
            if self.pubsub_enabled:
                redis_members = await self._room_roster.leave_room(
                    institution_id=inst_id,
                    room_id=room_id,
                    worker_id=self.worker_id,
                    connection_id=conn.connection_id,
                )
            if not notify_rooms or not conn.user_id:
                continue
            members = redis_members
            if members is None:
                async with self._lock:
                    members = self._build_local_room_roster_locked((inst_id, room_id))
            if members:
                role = conn.identity.role if conn.identity is not None else "student"
                await self.send_to_room(
                    inst_id,
                    room_id,
                    build_classroom_roster_envelope(
                        class_section=class_section,
                        action="left",
                        user_id=conn.user_id,
                        role=role,
                        member_count=len(members),
                        members=members,
                        correlation_id=conn.correlation_id,
                    ),
                )

    def _build_local_room_roster_locked(self, room_key: tuple[str, str]) -> list[dict[str, str]]:
        by_user: dict[str, str] = {}
        for cid in self._room_connections.get(room_key, ()):
            member_conn = self._connections.get(cid)
            if member_conn is None or not member_conn.user_id:
                continue
            role = member_conn.identity.role if member_conn.identity is not None else "student"
            by_user[member_conn.user_id] = role
        return [{"user_id": uid, "role": by_user[uid]} for uid in sorted(by_user)]

    def _detach_connection_locked(
        self, connection_id: str
    ) -> tuple[ManagedConnection | None, list[tuple[str, str, str]]]:
        conn = self._connections.pop(connection_id, None)
        if conn is None:
            return None, []
        if conn.user_id and conn.user_id in self._user_connections:
            user_set = self._user_connections[conn.user_id]
            user_set.discard(connection_id)
            if not user_set:
                del self._user_connections[conn.user_id]
        if conn.institution_id and conn.institution_id in self._institution_connections:
            inst_set = self._institution_connections[conn.institution_id]
            inst_set.discard(connection_id)
            if not inst_set:
                del self._institution_connections[conn.institution_id]
        detached_rooms: list[tuple[str, str, str]] = []
        for room_key in list(conn.rooms):
            label = self._room_labels.get(room_key, room_key[1])
            detached_rooms.append((room_key[0], room_key[1], label))
            room_set = self._room_connections.get(room_key)
            if room_set is not None:
                room_set.discard(connection_id)
                if not room_set:
                    del self._room_connections[room_key]
                    self._room_labels.pop(room_key, None)
        conn.rooms.clear()
        set_ws_active_connections(len(self._connections))
        return conn, detached_rooms

    def _remove_locked(self, connection_id: str) -> ManagedConnection | None:
        conn, _ = self._detach_connection_locked(connection_id)
        return conn

    async def disconnect(self, connection_id: str, *, reason: str = "client_close") -> bool:
        """Idempotently unregisters a connection, removes Redis presence, and stops its writer."""
        async with self._lock:
            conn, joined_rooms = self._detach_connection_locked(connection_id)

        if conn is None:
            return False

        await self._cleanup_presence(conn, joined_rooms=joined_rooms, notify_rooms=True)
        record_ws_disconnect(reason)
        if not conn.is_closed:
            await conn.close(code=WSCloseCode.NORMAL)
        else:
            await conn.stop_writer(drain=False)
        return True

    async def close_connection(
        self,
        connection_id: str,
        *,
        code: int = WSCloseCode.NORMAL,
        close_reason: str = "",
        metric_reason: str = "client_close",
    ) -> bool:
        async with self._lock:
            conn, joined_rooms = self._detach_connection_locked(connection_id)

        if conn is None:
            return False

        await self._cleanup_presence(conn, joined_rooms=joined_rooms, notify_rooms=True)
        record_ws_disconnect(metric_reason)
        await conn.close(code=code, reason=close_reason)
        return True

    async def _handle_writer_failure(self, connection_id: str, reason: str) -> None:
        await self.disconnect(connection_id, reason=reason)

    def enqueue_envelope(
        self,
        conn: ManagedConnection,
        envelope: WSEnvelope,
    ) -> bool:
        return self._enqueue_or_trip_slow_consumer(conn, envelope)

    def _enqueue_or_trip_slow_consumer(
        self,
        conn: ManagedConnection,
        envelope: WSEnvelope,
    ) -> bool:
        if conn.try_enqueue(envelope):
            return True
        if conn.claim_slow_consumer_eviction():
            task = asyncio.create_task(
                self.close_connection(
                    conn.connection_id,
                    code=WSCloseCode.POLICY_VIOLATION,
                    close_reason="Slow consumer",
                    metric_reason="slow_consumer",
                ),
                name=f"ws-evict-{conn.connection_id[:8]}",
            )
            self._slow_consumer_tasks.add(task)
            task.add_done_callback(self._slow_consumer_tasks.discard)
        return False

    async def send_to_connection(self, connection_id: str, envelope: WSEnvelope) -> bool:
        async with self._lock:
            conn = self._connections.get(connection_id)
        if conn is None:
            return False
        return self._enqueue_or_trip_slow_consumer(conn, envelope)

    async def send_to_user(
        self,
        user_id: str,
        envelope: WSEnvelope,
        *,
        institution_id: str | None = None,
        propagate: bool = True,
    ) -> int:
        async with self._lock:
            ids = list(self._user_connections.get(user_id, ()))
            targets = [
                self._connections[cid]
                for cid in ids
                if cid in self._connections
                and (
                    institution_id is None
                    or self._connections[cid].institution_id == institution_id
                )
            ]
        delivered = self._enqueue_batch(targets, envelope)

        if propagate and self.pubsub_enabled:
            target_inst = institution_id
            if target_inst is None and targets:
                target_inst = targets[0].institution_id
            channel = (
                build_tenant_ws_channel(target_inst)
                if target_inst
                else build_global_ws_channel()
            )
            await self._pubsub.publish(
                channel,
                PubSubDispatchMessage(
                    scope="user" if target_inst else "broadcast",
                    origin_worker_id=self.worker_id,
                    target_institution_id=target_inst,
                    target_user_id=user_id,
                    envelope=envelope.model_dump(mode="json"),
                    telemetry=inject_trace_context(correlation_id=envelope.correlation_id),
                ),
            )
        return delivered

    async def send_to_institution(
        self,
        institution_id: str,
        envelope: WSEnvelope,
        *,
        propagate: bool = True,
    ) -> int:
        async with self._lock:
            ids = list(self._institution_connections.get(institution_id, ()))
            targets = [self._connections[cid] for cid in ids if cid in self._connections]
        delivered = self._enqueue_batch(targets, envelope)

        if propagate and self.pubsub_enabled:
            await self._pubsub.publish(
                build_tenant_ws_channel(institution_id),
                PubSubDispatchMessage(
                    scope="institution",
                    origin_worker_id=self.worker_id,
                    target_institution_id=institution_id,
                    envelope=envelope.model_dump(mode="json"),
                    telemetry=inject_trace_context(correlation_id=envelope.correlation_id),
                ),
            )
        return delivered

    async def join_room(
        self,
        connection_id: str,
        room_id: str,
        *,
        class_section: str | None = None,
    ) -> tuple[bool, list[dict[str, str]]]:
        """Registers an authenticated connection into `(institution_id, room_id)`."""
        async with self._lock:
            conn = self._connections.get(connection_id)
            if conn is None or not conn.institution_id or not conn.user_id:
                return False, []
            inst_id = conn.institution_id
            user_id = conn.user_id
            role = conn.identity.role if conn.identity is not None else "student"
            room_key = (inst_id, room_id)
            was_new = room_key not in conn.rooms
            conn.rooms.add(room_key)
            self._room_connections.setdefault(room_key, set()).add(connection_id)
            if class_section:
                self._room_labels[room_key] = class_section
            local_roster = self._build_local_room_roster_locked(room_key)

        if self.pubsub_enabled:
            redis_roster = await self._room_roster.join_room(
                institution_id=inst_id,
                room_id=room_id,
                worker_id=self.worker_id,
                connection_id=connection_id,
                user_id=user_id,
                role=role,
            )
            if redis_roster is not None:
                return was_new, redis_roster
        return was_new, local_roster

    async def leave_room(
        self,
        connection_id: str,
        room_id: str,
    ) -> tuple[bool, list[dict[str, str]]]:
        """Removes a connection from `(institution_id, room_id)` and returns updated roster."""
        async with self._lock:
            conn = self._connections.get(connection_id)
            if conn is None or not conn.institution_id:
                return False, []
            inst_id = conn.institution_id
            room_key = (inst_id, room_id)
            was_member = room_key in conn.rooms
            conn.rooms.discard(room_key)
            room_set = self._room_connections.get(room_key)
            if room_set is not None:
                room_set.discard(connection_id)
                if not room_set:
                    del self._room_connections[room_key]
                    self._room_labels.pop(room_key, None)
            local_roster = self._build_local_room_roster_locked(room_key)

        if self.pubsub_enabled:
            redis_roster = await self._room_roster.leave_room(
                institution_id=inst_id,
                room_id=room_id,
                worker_id=self.worker_id,
                connection_id=connection_id,
            )
            if redis_roster is not None:
                return was_member, redis_roster
        return was_member, local_roster

    async def send_to_room(
        self,
        institution_id: str,
        room_id: str,
        envelope: WSEnvelope,
        *,
        propagate: bool = True,
    ) -> int:
        room_key = (institution_id, room_id)
        async with self._lock:
            ids = list(self._room_connections.get(room_key, ()))
            targets = [self._connections[cid] for cid in ids if cid in self._connections]
        delivered = self._enqueue_batch(targets, envelope)

        if propagate and self.pubsub_enabled:
            await self._pubsub.publish(
                build_tenant_ws_channel(institution_id),
                PubSubDispatchMessage(
                    scope="room",
                    origin_worker_id=self.worker_id,
                    target_institution_id=institution_id,
                    target_room=room_id,
                    envelope=envelope.model_dump(mode="json"),
                    telemetry=inject_trace_context(correlation_id=envelope.correlation_id),
                ),
            )
        return delivered

    async def get_room_roster(self, institution_id: str, room_id: str) -> list[dict[str, str]]:
        if self.pubsub_enabled:
            redis_roster = await self._room_roster.get_room_roster(institution_id, room_id)
            if redis_roster is not None:
                return redis_roster
        async with self._lock:
            return self._build_local_room_roster_locked((institution_id, room_id))

    async def broadcast_all(
        self,
        envelope: WSEnvelope,
        *,
        propagate: bool = True,
    ) -> int:
        async with self._lock:
            targets = list(self._connections.values())
        delivered = self._enqueue_batch(targets, envelope)

        if propagate and self.pubsub_enabled:
            await self._pubsub.publish(
                build_global_ws_channel(),
                PubSubDispatchMessage(
                    scope="broadcast",
                    origin_worker_id=self.worker_id,
                    envelope=envelope.model_dump(mode="json"),
                    telemetry=inject_trace_context(correlation_id=envelope.correlation_id),
                ),
            )
        return delivered

    def _enqueue_batch(self, targets: Iterable[ManagedConnection], envelope: WSEnvelope) -> int:
        delivered = 0
        for conn in targets:
            if self._enqueue_or_trip_slow_consumer(conn, envelope):
                delivered += 1
        return delivered

    async def _revoke_targets(
        self,
        targets: list[ManagedConnection],
        *,
        code: int,
        reason: str,
        metric_reason: str,
    ) -> int:
        if not targets:
            return 0

        async def _close_revoked(conn: ManagedConnection) -> None:
            await self._cleanup_presence(conn)
            record_ws_disconnect(metric_reason)
            closing = build_closing_envelope(
                reason=metric_reason,
                correlation_id=conn.correlation_id,
            )
            await conn.close(code=code, reason=reason, closing_envelope=closing)

        await asyncio.gather(*(_close_revoked(c) for c in targets), return_exceptions=True)
        return len(targets)

    async def revoke_user_connections(
        self,
        user_id: str,
        *,
        code: int = WSCloseCode.UNAUTHORIZED,
        reason: str = "Session revoked",
        propagate: bool = True,
    ) -> int:
        """Immediately terminates all active WebSockets for a user across local & remote workers."""
        async with self._lock:
            ids = list(self._user_connections.get(user_id, ()))
            targets = [
                removed
                for cid in ids
                if (removed := self._remove_locked(cid)) is not None
            ]
        closed_count = await self._revoke_targets(
            targets,
            code=code,
            reason=reason,
            metric_reason="user_revoked",
        )

        if propagate and self.pubsub_enabled:
            await self._pubsub.publish(
                build_global_ws_channel(),
                PubSubDispatchMessage(
                    scope="control",
                    origin_worker_id=self.worker_id,
                    target_user_id=user_id,
                    control_action="revoke_user",
                    close_code=int(code),
                    reason=reason,
                    telemetry=inject_trace_context(),
                ),
            )
        return closed_count

    async def revoke_institution_connections(
        self,
        institution_id: str,
        *,
        code: int = WSCloseCode.FORBIDDEN,
        reason: str = "Institution suspended",
        propagate: bool = True,
    ) -> int:
        """Immediately terminates all active WebSockets for an institution across all workers."""
        async with self._lock:
            ids = list(self._institution_connections.get(institution_id, ()))
            targets = [
                removed
                for cid in ids
                if (removed := self._remove_locked(cid)) is not None
            ]
        closed_count = await self._revoke_targets(
            targets,
            code=code,
            reason=reason,
            metric_reason="institution_suspended",
        )

        if propagate and self.pubsub_enabled:
            await self._pubsub.publish(
                build_tenant_ws_channel(institution_id),
                PubSubDispatchMessage(
                    scope="control",
                    origin_worker_id=self.worker_id,
                    target_institution_id=institution_id,
                    control_action="revoke_institution",
                    close_code=int(code),
                    reason=reason,
                    telemetry=inject_trace_context(),
                ),
            )
        return closed_count

    async def _handle_pubsub_dispatch(self, msg: PubSubDispatchMessage) -> None:
        parent_ctx, _ = extract_trace_context(msg.telemetry)
        token = otel_context.attach(parent_ctx)
        try:
            if msg.scope == "control":
                if msg.control_action == "revoke_user" and msg.target_user_id:
                    await self.revoke_user_connections(
                        msg.target_user_id,
                        code=msg.close_code or WSCloseCode.UNAUTHORIZED,
                        reason=msg.reason or "Session revoked",
                        propagate=False,
                    )
                elif msg.control_action == "revoke_institution" and msg.target_institution_id:
                    await self.revoke_institution_connections(
                        msg.target_institution_id,
                        code=msg.close_code or WSCloseCode.FORBIDDEN,
                        reason=msg.reason or "Institution suspended",
                        propagate=False,
                    )
                elif msg.control_action == "evict_connection" and msg.target_connection_id:
                    await self.close_connection(
                        msg.target_connection_id,
                        code=msg.close_code or WSCloseCode.CONNECTION_LIMIT_EXCEEDED,
                        close_reason=msg.reason or "Superseded by newer connection",
                        metric_reason="capacity_evicted",
                    )
                return

            if not msg.envelope:
                return
            try:
                envelope = WSEnvelope.model_validate(msg.envelope)
            except ValidationError:
                logger.warning("Dropped malformed envelope in Pub/Sub relay scope=%s", msg.scope)
                return

            if msg.target_user_id:
                await self.send_to_user(
                    msg.target_user_id,
                    envelope,
                    institution_id=msg.target_institution_id,
                    propagate=False,
                )
            elif msg.scope == "room" and msg.target_institution_id and msg.target_room:
                await self.send_to_room(
                    msg.target_institution_id,
                    msg.target_room,
                    envelope,
                    propagate=False,
                )
            elif msg.scope == "institution" and msg.target_institution_id:
                await self.send_to_institution(
                    msg.target_institution_id,
                    envelope,
                    propagate=False,
                )
            elif msg.scope == "broadcast":
                await self.broadcast_all(envelope, propagate=False)
        finally:
            otel_context.detach(token)

    async def get_online_users(self, institution_id: str) -> list[str]:
        """Returns cluster-wide online user IDs with fail-soft fallback to local worker."""
        if self.pubsub_enabled:
            online = await self._presence.get_online_users(institution_id)
            if online is not None:
                return online
        async with self._lock:
            ids = list(self._institution_connections.get(institution_id, ()))
            return sorted(
                {
                    self._connections[cid].user_id
                    for cid in ids
                    if cid in self._connections and self._connections[cid].user_id
                }
            )

    async def shutdown(self, *, timeout: float | None = None) -> int:
        """
        Gracefully drains all active connections during application shutdown:
        stops Pub/Sub subscriber + heartbeats, cleans Redis presence, sends
        `system.closing`, closes sockets with `1001 Going Away`, and awaits drain.
        """
        self._draining = True
        drain_timeout = timeout if timeout is not None else settings.WS_CLOSE_DRAIN_TIMEOUT_SECONDS

        await self._pubsub.stop()

        if self._heartbeat_task is not None:
            if not self._heartbeat_task.done():
                self._heartbeat_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._heartbeat_task
            self._heartbeat_task = None

        async with self._lock:
            detached = [
                self._detach_connection_locked(cid)
                for cid in list(self._connections.keys())
            ]
            self._connections.clear()
            self._user_connections.clear()
            self._institution_connections.clear()
            self._room_connections.clear()
            self._room_labels.clear()
            set_ws_active_connections(0)

        async def _close_one(conn: ManagedConnection, joined_rooms: list[tuple[str, str, str]]) -> None:
            await self._cleanup_presence(conn, joined_rooms=joined_rooms, notify_rooms=False)
            closing = build_closing_envelope(
                reason="server_shutdown",
                correlation_id=conn.correlation_id,
            )
            record_ws_disconnect("server_shutdown")
            await conn.close(
                code=WSCloseCode.GOING_AWAY,
                reason="Server shutting down",
                closing_envelope=closing,
            )

        active = [(c, rooms) for c, rooms in detached if c is not None]
        if active:
            try:
                await asyncio.wait_for(
                    asyncio.gather(
                        *(_close_one(c, rooms) for c, rooms in active),
                        return_exceptions=True,
                    ),
                    timeout=drain_timeout,
                )
            except TimeoutError:
                logger.warning(
                    "Timed out draining %d WebSocket connections after %.2fs",
                    len(active),
                    drain_timeout,
                )

        for pending_task in list(self._slow_consumer_tasks):
            if not pending_task.done():
                pending_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await pending_task
        self._slow_consumer_tasks.clear()
        return len(active)

    def snapshot(self) -> dict[str, int | bool | float | str]:
        return {
            "enabled": bool(settings.WS_ENABLED),
            "draining": self._draining,
            "worker_id": self.worker_id[:8],
            "pubsub_enabled": self.pubsub_enabled,
            "pubsub_connected": self._pubsub.is_connected,
            "active_connections": len(self._connections),
            "active_users": len(self._user_connections),
            "active_institutions": len(self._institution_connections),
            "active_rooms": len(self._room_connections),
            "heartbeat_interval_seconds": self.heartbeat_interval_seconds,
            "heartbeat_timeout_seconds": self.heartbeat_timeout_seconds,
        }


websocket_manager = WebSocketManager()
