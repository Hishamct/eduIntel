"""
backend/app/realtime/__init__.py

Phase 9 Real-Time Communication & WebSocket Transport Package.
"""

from app.realtime.auth import WSIdentityContext, WSTicketResponse
from app.realtime.connection import ManagedConnection
from app.realtime.manager import WebSocketManager, websocket_manager
from app.realtime.presence import RedisPresenceTracker
from app.realtime.pubsub import (
    PubSubDispatchMessage,
    RedisPubSubRelay,
    publish_institution_event,
    publish_user_event,
)
from app.realtime.router import router as realtime_router
from app.realtime.schemas import (
    WS_PROTOCOL_VERSION,
    WSCloseCode,
    WSEnvelope,
    WSEventType,
    WSInboundEnvelope,
    WSProtocolError,
)

__all__ = [
    "ManagedConnection",
    "PubSubDispatchMessage",
    "RedisPresenceTracker",
    "RedisPubSubRelay",
    "WSCloseCode",
    "WSEnvelope",
    "WSEventType",
    "WSIdentityContext",
    "WSInboundEnvelope",
    "WSProtocolError",
    "WSTicketResponse",
    "WS_PROTOCOL_VERSION",
    "WebSocketManager",
    "publish_institution_event",
    "publish_user_event",
    "realtime_router",
    "websocket_manager",
]
