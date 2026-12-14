"""
backend/app/realtime/connection.py

Phase 9 Step 9.1: Single-Writer Managed WebSocket Connection & Backpressure Queue.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from fastapi import WebSocket, WebSocketDisconnect

from app.core.config import settings
from app.observability.metrics import record_ws_drop, record_ws_message
from app.realtime.schemas import WSCloseCode, WSEnvelope

if TYPE_CHECKING:
    from app.realtime.auth import WSIdentityContext

logger = logging.getLogger("app.realtime.connection")

SlowConsumerHandler = Callable[["ManagedConnection"], Awaitable[None]]


class ManagedConnection:
    """
    Wraps a single live ASGI WebSocket with a bounded single-writer outbound queue
    to prevent frame interleaving races and protect worker RAM against slow peers.
    """

    def __init__(
        self,
        websocket: WebSocket,
        *,
        correlation_id: str,
        user_id: str | None = None,
        institution_id: str | None = None,
        identity: WSIdentityContext | None = None,
        connection_id: str | None = None,
        queue_size: int | None = None,
        on_writer_failure: Callable[[str, str], Awaitable[None]] | None = None,
    ) -> None:
        self.connection_id: str = connection_id or uuid4().hex
        self.websocket: WebSocket = websocket
        self.correlation_id: str = correlation_id
        self.identity: WSIdentityContext | None = identity
        self.user_id: str | None = str(identity.user_id) if identity is not None else user_id
        self.institution_id: str | None = (
            str(identity.institution_id) if identity is not None else institution_id
        )
        self.connected_at: datetime = datetime.now(UTC)
        now = time.monotonic()
        self.connected_monotonic: float = now
        self.last_seen_monotonic: float = now

        cap = queue_size if queue_size is not None else settings.WS_OUTBOUND_QUEUE_SIZE
        self.outbound_queue: asyncio.Queue[tuple[str, str] | None] = asyncio.Queue(maxsize=cap)
        self._writer_task: asyncio.Task[None] | None = None
        self._on_writer_failure = on_writer_failure
        self._closed: bool = False
        self.slow_consumer_tripped: bool = False
        self._eviction_scheduled: bool = False
        self.rooms: set[tuple[str, str]] = set()

    @property
    def is_closed(self) -> bool:
        return self._closed

    def mark_activity(self) -> None:
        """Refreshes peer liveness monotonic timestamp upon inbound frame receipt."""
        self.last_seen_monotonic = time.monotonic()

    def claim_slow_consumer_eviction(self) -> bool:
        """Latches slow-consumer cleanup once so burst sends never spawn duplicate eviction tasks."""
        if not self.slow_consumer_tripped or self._closed or self._eviction_scheduled:
            return False
        self._eviction_scheduled = True
        return True

    def start_writer(self) -> None:
        if self._writer_task is None and not self._closed:
            self._writer_task = asyncio.create_task(
                self._writer_loop(),
                name=f"ws-writer-{self.connection_id[:8]}",
            )

    def try_enqueue(self, envelope: WSEnvelope) -> bool:
        """
        Non-blocking enqueue into the connection's bounded send buffer.
        Returns False when queue is full (slow-consumer signal) or connection is closed.
        """
        if self._closed:
            return False

        serialized = envelope.to_json_text()
        try:
            self.outbound_queue.put_nowait((serialized, envelope.type))
            return True
        except asyncio.QueueFull:
            self.slow_consumer_tripped = True
            record_ws_drop("queue_full")
            logger.warning(
                "WebSocket outbound queue full; disconnecting slow consumer connection_id=%s",
                self.connection_id,
            )
            return False

    async def _writer_loop(self) -> None:
        try:
            while not self._closed:
                item = await self.outbound_queue.get()
                if item is None:
                    break
                text_frame, event_type = item
                await self.websocket.send_text(text_frame)
                record_ws_message("outbound", event_type)
        except asyncio.CancelledError:
            raise
        except (WebSocketDisconnect, RuntimeError, ConnectionError, OSError) as exc:
            logger.debug(
                "WebSocket writer stopped on transport close connection_id=%s error=%s",
                self.connection_id,
                exc,
            )
            if not self._closed and self._on_writer_failure is not None:
                await self._on_writer_failure(self.connection_id, "client_close")
        except Exception as exc:
            logger.warning(
                "Unexpected WebSocket writer failure connection_id=%s error=%s",
                self.connection_id,
                exc,
            )
            if not self._closed and self._on_writer_failure is not None:
                await self._on_writer_failure(self.connection_id, "error")

    async def stop_writer(self, *, drain: bool = False) -> None:
        if self._writer_task is None:
            return
        task = self._writer_task
        if drain:
            with contextlib.suppress(asyncio.QueueFull):
                self.outbound_queue.put_nowait(None)
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=1.0)
                self._writer_task = None
                return
            except (TimeoutError, asyncio.CancelledError):
                pass
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._writer_task = None

    async def close(
        self,
        code: int = WSCloseCode.NORMAL,
        reason: str = "",
        *,
        closing_envelope: WSEnvelope | None = None,
    ) -> bool:
        """
        Idempotently stops the writer task first (preventing send_text races),
        optionally sends one final closing envelope, and closes the WebSocket.
        Returns True if this call transitioned the connection to closed.
        """
        if self._closed:
            return False
        self._closed = True
        await self.stop_writer(drain=False)
        if closing_envelope is not None:
            with contextlib.suppress(Exception):
                await self.websocket.send_text(closing_envelope.to_json_text())
        with contextlib.suppress(Exception):
            await self.websocket.close(code=int(code), reason=reason[:120])
        return True
