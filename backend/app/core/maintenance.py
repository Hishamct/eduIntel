"""
backend/app/core/maintenance.py

Shared deployment-wide quiescence / maintenance flag helper (ADR-0009, Phase 8 Step 8.5).
Used by FastAPI HTTP write middleware, `/health` probe, and background job daemons
(`OutboxDispatcher`, `JobReaper`) so consistent backup snapshots pause both HTTP and daemon DB writes.
"""

from __future__ import annotations

import os

from app.core.config import settings


def is_maintenance_mode() -> bool:
    """Return True when the shared maintenance/quiescence flag file exists."""
    flag_path = getattr(settings, "MAINTENANCE_FLAG_PATH", None)
    return bool(flag_path and os.path.exists(flag_path))
