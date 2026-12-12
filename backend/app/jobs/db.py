"""
backend/app/jobs/db.py

Shared database engine and tenant-scoped session helpers for isolated
background job daemons (dispatcher, worker, reaper).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.database import build_engine_connect_args
from app.core.tenant import normalize_institution_id
from app.observability.otel import instrument_sqlalchemy_engine


def resolve_daemon_database_url(configured_url: str | None, *, daemon_name: str) -> str:
    """
    Resolves the SQLAlchemy async database URL for a background daemon.
    In production, requires an explicit dedicated role URL (never falls back to
    the web API role). In development/testing, falls back to DATABASE_URL when
    a dedicated URL is not explicitly provided.
    """
    if configured_url and configured_url.strip():
        return configured_url.strip()
    if settings.is_production:
        raise RuntimeError(
            f"In production, dedicated database credentials must be configured for {daemon_name}."
        )
    return settings.DATABASE_URL


def create_daemon_engine(
    database_url: str,
    *,
    pool_size: int | None = None,
    max_overflow: int | None = None,
) -> AsyncEngine:
    """Creates a bounded, pre-pinging AsyncEngine dedicated to a daemon process."""
    effective_pool_size = settings.JOB_DAEMON_DB_POOL_SIZE if pool_size is None else pool_size
    effective_max_overflow = (
        settings.JOB_DAEMON_DB_MAX_OVERFLOW if max_overflow is None else max_overflow
    )
    daemon_engine = create_async_engine(
        database_url,
        echo=settings.DB_ECHO,
        future=True,
        pool_size=effective_pool_size,
        max_overflow=effective_max_overflow,
        pool_timeout=settings.DB_POOL_TIMEOUT,
        pool_recycle=settings.DB_POOL_RECYCLE,
        pool_pre_ping=settings.DB_POOL_PRE_PING,
        pool_use_lifo=settings.DB_POOL_USE_LIFO,
        connect_args=build_engine_connect_args(),
    )
    instrument_sqlalchemy_engine(daemon_engine)
    return daemon_engine


def create_daemon_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Creates an AsyncSession factory bound to a daemon AsyncEngine."""
    return async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )


@asynccontextmanager
async def daemon_tenant_session_scope(
    session_factory: async_sessionmaker[AsyncSession],
    institution_id: uuid.UUID | str,
) -> AsyncGenerator[AsyncSession, None]:
    """
    Opens a transaction-scoped AsyncSession on the worker's dedicated engine
    with `app.current_institution_id` bound via `set_config(..., true)` so
    PostgreSQL FORCE ROW LEVEL SECURITY strictly isolates tenant mutations.
    """
    inst_uuid = (
        normalize_institution_id(institution_id)
        if isinstance(institution_id, str)
        else institution_id
    )
    if inst_uuid is None:
        raise ValueError(f"Invalid institution_id for tenant session scope: '{institution_id}'")

    async with session_factory() as session:
        async with session.begin():
            await session.execute(
                text("SELECT set_config('app.current_institution_id', :inst_id, true)"),
                {"inst_id": str(inst_uuid)},
            )
            yield session
