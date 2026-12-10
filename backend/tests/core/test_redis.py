"""
backend/tests/core/test_redis.py

Automated Test Suite for Redis Infrastructure & Connection Management (Phase 6 Step 6.1).

Verifies:
1. Configuration parsing, default values, and URL scheme validation.
2. Canonical tenant key namespacing (eduintel:{env}:{institution_id}:{domain}:{key})
   and explicit platform-wide global key namespacing (eduintel:{env}:global:{domain}:{key}).
3. Zero credential leakage via URL masking.
4. Health endpoint security: zero connection strings, passwords, or hostnames in GET /health/redis.
5. Bounded connection pool lifecycle, singleton management, and idempotent shutdown.
6. Fail-soft startup behavior (degraded mode without application crash).
7. Auto-recovery without restart: Redis becoming available after startup, recovering,
   executing operations, transitioning back to degraded on subsequent failure, and safe shutdown.
8. Runtime failure detection: record_failure, client_context auto-detection, and concurrent recovery.
9. Live Redis integration test against active REDIS_URL (executes live I/O when Redis is reachable,
   cleanly skips when offline in un-containerized local environments).
10. Core application isolation: GET /health remains HTTP 200 regardless of Redis operational state.
11. FastAPI dependency injection (get_redis) and RedisUnavailableError contract.
"""

from __future__ import annotations

import asyncio
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import redis.asyncio as aioredis
from httpx import ASGITransport, AsyncClient
from redis.asyncio.connection import ConnectionPool
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from app.core.config import Settings, settings
from app.core.redis import (
    RedisManager,
    RedisUnavailableError,
    build_global_redis_key,
    build_redis_key,
    get_redis,
    mask_redis_url,
)
from app.main import app


@pytest.fixture(scope="session", autouse=True)
def verify_and_prepare_test_database():
    """
    Overrides the database verification session fixture from conftest.py
    for Redis isolated unit tests that do not require PostgreSQL.
    """
    pass


# ==============================================================================
# 1. Configuration & URL Scheme Validation Tests
# ==============================================================================


class TestRedisConfiguration:
    """Verifies Redis settings defaults, environment parsing, and URL scheme safety."""

    def test_default_redis_settings(self):
        """Proves default local development settings align with Step 6.1 architecture."""
        assert settings.REDIS_URL == "redis://localhost:6379/0"
        assert settings.REDIS_MAX_CONNECTIONS == 20
        assert settings.REDIS_SOCKET_TIMEOUT_SECONDS == 2.0
        assert settings.REDIS_CONNECT_TIMEOUT_SECONDS == 2.0
        assert settings.REDIS_HEALTH_CHECK_INTERVAL_SECONDS == 30
        assert settings.REDIS_RETRY_ON_TIMEOUT is True

    def test_valid_redis_url_schemes(self):
        """Proves valid schemes (redis://, rediss://, unix://) pass validator."""
        for valid_url in [
            "redis://127.0.0.1:6379/0",
            "redis://:authpass@localhost:6379/1",
            "rediss://cluster.example.com:6380/0",
            "unix:///var/run/redis/redis.sock?db=0",
        ]:
            validated = Settings.validate_redis_url(valid_url)
            assert validated == valid_url

    def test_invalid_redis_url_schemes_rejected(self):
        """Proves unsupported or dangerous schemes are rejected fail-closed."""
        for invalid_url in [
            "http://localhost:6379",
            "https://localhost:6379",
            "postgresql://localhost:5432/db",
            "tcp://localhost:6379",
            "ftp://redis.example.com",
            "",
            "   ",
        ]:
            with pytest.raises(ValueError, match="Must begin with redis://, rediss://, or unix://"):
                Settings.validate_redis_url(invalid_url)


# ==============================================================================
# 2. Canonical Multi-Tenant & Global Namespacing Tests
# ==============================================================================


class TestRedisKeyNamespacing:
    """Verifies tenant and global key construction."""

    def test_canonical_tenant_key_generation(self):
        inst_id = uuid.uuid4()
        key = build_redis_key(inst_id, "jobs", "job_12345", env="production")
        assert key == f"eduintel:production:{str(inst_id).lower()}:jobs:job_12345"

    def test_tenant_case_normalization_and_stripping(self):
        inst_str = "A1B2C3D4-E5F6-7890-ABCD-EF1234567890"
        key = build_redis_key(inst_str, "  STREAM_BUFFER  ", "  active_streams  ", env="TESTING")
        assert key == f"eduintel:testing:{inst_str.lower()}:stream_buffer:active_streams"

    def test_tenant_empty_boundary_inputs_rejected(self):
        with pytest.raises(ValueError, match="must all be non-empty strings"):
            build_redis_key("", "jobs", "test")

        with pytest.raises(ValueError, match="must all be non-empty strings"):
            build_redis_key(uuid.uuid4(), "", "test")

        with pytest.raises(ValueError, match="must all be non-empty strings"):
            build_redis_key(uuid.uuid4(), "jobs", "")

    def test_tenant_key_rejects_reserved_global_keyword(self):
        """Proves tenant helper prevents using 'global' as institution identity."""
        with pytest.raises(ValueError, match="Reserved institution_id 'global' is not permitted"):
            build_redis_key("global", "locks", "system_freeze")

    def test_canonical_global_key_generation(self):
        """Proves global keys follow explicit eduintel:{env}:global:{domain}:{key} pattern."""
        key = build_global_redis_key("locks", "maintenance_mode", env="production")
        assert key == "eduintel:production:global:locks:maintenance_mode"

    def test_global_case_normalization_and_stripping(self):
        key = build_global_redis_key("  RATE_LIMITS  ", "  platform_burst  ", env="STAGING")
        assert key == "eduintel:staging:global:rate_limits:platform_burst"

    def test_global_empty_boundary_inputs_rejected(self):
        with pytest.raises(ValueError, match="domain and key must all be non-empty strings"):
            build_global_redis_key("", "test")

        with pytest.raises(ValueError, match="domain and key must all be non-empty strings"):
            build_global_redis_key("locks", "")


# ==============================================================================
# 3. Credential Masking Tests
# ==============================================================================


class TestRedisCredentialMasking:
    """Verifies zero password or authentication token leakage in logs."""

    def test_password_in_url_is_masked(self):
        url = "redis://:super_secret_password@127.0.0.1:6379/0"
        masked = mask_redis_url(url)
        assert "super_secret_password" not in masked
        assert masked == "redis://:***@127.0.0.1:6379/0"

    def test_user_and_password_in_url_is_masked(self):
        url = "rediss://app_admin:very_secret_pass@cache.cloud.com:6380/2"
        masked = mask_redis_url(url)
        assert "very_secret_pass" not in masked
        assert masked == "rediss://app_admin:***@cache.cloud.com:6380/2"

    def test_url_without_password_remains_unchanged(self):
        url = "redis://localhost:6379/0"
        masked = mask_redis_url(url)
        assert masked == "redis://localhost:6379/0"

    def test_none_or_empty_url_returns_unconfigured(self):
        assert mask_redis_url(None) == "unconfigured"
        assert mask_redis_url("") == "unconfigured"


# ==============================================================================
# 4. Connection Pool & Lifecycle Tests
# ==============================================================================


class TestRedisLifecycleAndPool:
    """Verifies asynchronous connection pool initialization, singleton reuse, and clean shutdown."""

    @pytest.mark.asyncio
    async def test_initialize_and_close_lifecycle(self):
        manager = RedisManager()
        mock_client = AsyncMock()
        mock_client.ping = AsyncMock(return_value=True)
        mock_pool = AsyncMock()

        with patch("app.core.redis.ConnectionPool.from_url", return_value=mock_pool) as mock_pool_cls, patch(
            "app.core.redis.aioredis.Redis", return_value=mock_client
        ):
            # 1. Initialize
            await manager.initialize()
            assert manager.is_reachable is True
            assert manager.last_error is None
            assert manager.client is mock_client
            mock_client.ping.assert_awaited_once()

            # 2. Idempotent initialization does not recreate client
            await manager.initialize()
            assert mock_pool_cls.call_count == 1

            # 3. Clean shutdown
            await manager.close()
            assert manager.is_reachable is False
            assert manager.client is None
            if hasattr(mock_client, "aclose") and mock_client.aclose.await_count > 0:
                mock_client.aclose.assert_awaited_once()
            else:
                mock_client.close.assert_awaited_once()
            mock_pool.disconnect.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_safe_repeated_shutdown(self):
        """Proves calling close() multiple times or when never initialized is idempotent and safe."""
        manager = RedisManager()
        assert manager.client is None
        await manager.close()
        assert manager.client is None
        await manager.close()
        assert manager.is_reachable is False

    @pytest.mark.asyncio
    async def test_get_redis_dependency_raises_when_unavailable(self):
        """Proves get_redis dependency raises RedisUnavailableError if client is unreachable."""
        manager = RedisManager()
        manager._client = None
        manager._is_reachable = False
        manager._is_closed = True

        with patch("app.core.redis.redis_manager", manager):
            manager.initialize = AsyncMock()
            with pytest.raises(RedisUnavailableError, match="Redis manager has been closed"):
                await get_redis()


# ==============================================================================
# 5. Recovery Behavior Tests
# ==============================================================================


class TestRedisRecoveryBehavior:
    """
    Verifies multi-stage operational lifecycle:
    1. Redis unavailable at startup -> fail-soft boot.
    2. Redis becomes available -> auto-recovery without restart.
    3. Safe shutdown.
    """

    @pytest.mark.asyncio
    async def test_full_recovery_lifecycle_without_restart(self):
        manager = RedisManager()
        manager._recovery_cooldown_seconds = 0.0

        mock_client = AsyncMock()
        mock_pool = AsyncMock()

        # Phase 1: Redis is unavailable at startup
        mock_client.ping = AsyncMock(side_effect=RedisConnectionError("Connection refused by peer"))

        with patch("app.core.redis.ConnectionPool.from_url", return_value=mock_pool), patch(
            "app.core.redis.aioredis.Redis", return_value=mock_client
        ):
            await manager.initialize()
            assert manager.is_reachable is False
            assert "ConnectionError" in (manager.last_error or "")

            with pytest.raises(RedisUnavailableError, match="Redis client is unavailable"):
                await manager.get_client()

            # Phase 2: Redis recovers and becomes available
            mock_client.ping = AsyncMock(return_value=True)
            mock_client.get = AsyncMock(return_value=b"test_value")
            mock_client.set = AsyncMock(return_value=True)

            client = await manager.get_client()
            assert manager.is_reachable is True
            assert manager.last_error is None

            # Phase 3: Execute operations on recovered client
            await client.set("key", "value")
            val = await client.get("key")
            assert val == b"test_value"
            mock_client.set.assert_awaited_once_with("key", "value")
            mock_client.get.assert_awaited_once_with("key")

            # Phase 4: Redis becomes unavailable again
            manager.record_failure(RedisConnectionError("Lost connection to Redis"))
            assert manager.is_reachable is False

            mock_client.ping = AsyncMock(side_effect=RedisConnectionError("Host unreachable"))
            with pytest.raises(RedisUnavailableError, match="Redis client is unavailable"):
                await manager.get_client()

            # Phase 5: Safe shutdown
            await manager.close()
            assert manager.is_reachable is False
            assert manager.client is None


# ==============================================================================
# 6. Runtime Failure Detection & Concurrency Control Tests
# ==============================================================================


class TestRuntimeFailureAndConcurrency:
    """
    Verifies runtime error handling, client_context auto-detection,
    concurrency control during recovery, and rate-limited probing.
    """

    @pytest.mark.asyncio
    async def test_runtime_failure_via_record_failure(self):
        """Proves record_failure immediately marks manager unreachable."""
        manager = RedisManager()
        manager._is_reachable = True
        mock_client = AsyncMock()
        manager._client = mock_client
        manager._pool = AsyncMock()

        # Simulate runtime exception
        manager.record_failure(RedisConnectionError("Broken pipe"))
        assert manager.is_reachable is False
        assert "Broken pipe" in (manager.last_error or "")

    @pytest.mark.asyncio
    async def test_runtime_failure_via_client_context(self):
        """Proves client_context automatically intercepts runtime connection errors."""
        manager = RedisManager()
        manager._is_reachable = True
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=RedisConnectionError("Connection reset by peer"))
        manager._client = mock_client
        manager._pool = AsyncMock()

        # Running command inside context manager
        with pytest.raises(RedisConnectionError, match="Connection reset by peer"):
            async with manager.client_context() as client:
                await client.get("some_key")

        # Proves manager automatically transitioned to unreachable
        assert manager.is_reachable is False
        assert "Connection reset by peer" in (manager.last_error or "")

    @pytest.mark.asyncio
    async def test_concurrent_recovery_attempts_controlled(self):
        """
        Proves double-checked locking prevents a thundering herd / ping storm
        when multiple concurrent requests attempt recovery simultaneously.
        """
        manager = RedisManager()
        manager._is_reachable = False
        manager._last_check_timestamp = 0.0
        manager._recovery_cooldown_seconds = 0.0

        mock_client = AsyncMock()
        # Slow ping to simulate network round-trip during concurrent arrival
        async def slow_ping():
            await asyncio.sleep(0.02)
            return True

        mock_client.ping = AsyncMock(side_effect=slow_ping)
        manager._client = mock_client
        manager._pool = AsyncMock()

        # 20 concurrent requests attempt to get client at the same instant
        tasks = [manager.get_client() for _ in range(20)]
        results = await asyncio.gather(*tasks)

        assert len(results) == 20
        for client in results:
            assert client is mock_client

        assert manager.is_reachable is True
        # CRITICAL ASSERTION: Ping was awaited only ONCE, not 20 times!
        assert mock_client.ping.await_count == 1

    @pytest.mark.asyncio
    async def test_repeated_failures_without_excessive_probing(self):
        """Proves cooldown period prevents probing more frequently than allowed."""
        manager = RedisManager()
        manager._is_reachable = False
        manager._recovery_cooldown_seconds = 5.0  # 5-second cooldown

        mock_client = AsyncMock()
        mock_client.ping = AsyncMock(side_effect=RedisConnectionError("Host down"))
        manager._client = mock_client
        manager._pool = AsyncMock()

        # First call probes and fails
        with pytest.raises(RedisUnavailableError):
            await manager.get_client()
        assert mock_client.ping.await_count == 1

        # Second and third calls in rapid succession (within cooldown) do NOT ping again
        with pytest.raises(RedisUnavailableError):
            await manager.get_client()
        with pytest.raises(RedisUnavailableError):
            await manager.get_client()

        # Ping count must remain exactly 1 (zero redundant pings during cooldown)
        assert mock_client.ping.await_count == 1


# ==============================================================================
# 7. Health Probe Security & Endpoint Tests
# ==============================================================================


class TestRedisHealthProbeAndSecurity:
    """Verifies /health/redis security: zero URL, credential, or host leakage."""

    @pytest.mark.asyncio
    async def test_check_health_healthy_safe_payload(self):
        manager = RedisManager()
        mock_client = AsyncMock()
        mock_client.ping = AsyncMock(return_value=True)
        manager._client = mock_client
        manager._is_closed = False

        mock_pool = MagicMock()
        mock_pool.max_connections = 20
        mock_pool._in_use_connections = {1, 2}
        mock_pool._available_connections = [3, 4, 5]
        manager._pool = mock_pool

        result = await manager.check_health()
        assert result["status"] == "healthy"
        assert result["reachable"] is True
        assert isinstance(result["latency_ms"], float)
        assert result["error"] is None
        assert result["pool"] == {
            "max_connections": 20,
            "in_use": 2,
            "available": 3,
        }
        # CRITICAL SECURITY ASSERTION: No url, host, port, or passwords
        assert "url" not in result
        assert "host" not in result
        assert "password" not in result

    @pytest.mark.asyncio
    async def test_check_health_connection_error_safe_payload(self):
        manager = RedisManager()
        mock_client = AsyncMock()
        mock_client.ping = AsyncMock(side_effect=RedisConnectionError("Connection refused"))
        manager._client = mock_client
        manager._is_closed = False

        result = await manager.check_health()
        assert result["status"] == "unhealthy"
        assert result["reachable"] is False
        assert result["latency_ms"] is None
        assert "ConnectionError" in result["error"]
        assert "url" not in result

    @pytest.mark.asyncio
    async def test_check_health_timeout_error_safe_payload(self):
        manager = RedisManager()
        mock_client = AsyncMock()
        mock_client.ping = AsyncMock(side_effect=RedisTimeoutError("Socket read timeout"))
        manager._client = mock_client
        manager._is_closed = False

        result = await manager.check_health()
        assert result["status"] == "unhealthy"
        assert result["reachable"] is False
        assert "TimeoutError" in result["error"]
        assert "url" not in result

    @pytest.mark.asyncio
    async def test_check_health_uninitialized_safe_payload(self):
        manager = RedisManager()
        manager._client = None
        manager._is_closed = True

        result = await manager.check_health()
        assert result["status"] == "unhealthy"
        assert result["reachable"] is False
        assert "not initialized" in result["error"]
        assert "url" not in result

    @pytest.mark.asyncio
    async def test_redis_health_endpoint_healthy_no_leakage(self):
        """Proves GET /health/redis returns HTTP 200 without exposing connection URLs or secrets."""
        healthy_payload = {
            "status": "healthy",
            "reachable": True,
            "latency_ms": 1.25,
            "configured": True,
            "pool": {"max_connections": 20, "in_use": 1, "available": 4},
            "error": None,
        }

        with patch("app.core.redis.redis_manager.check_health", AsyncMock(return_value=healthy_payload)):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                response = await client.get("/health/redis")
                assert response.status_code == 200
                data = response.json()
                assert data["status"] == "healthy"
                assert data["reachable"] is True
                assert data["latency_ms"] == 1.25
                assert data["pool"]["max_connections"] == 20
                assert "url" not in data
                raw_text = response.text
                assert "localhost" not in raw_text
                assert "6379" not in raw_text
                assert "redis://" not in raw_text

    @pytest.mark.asyncio
    async def test_redis_health_endpoint_degraded_no_leakage(self):
        """Proves GET /health/redis returns HTTP 503 without exposing secrets."""
        unhealthy_payload = {
            "status": "unhealthy",
            "reachable": False,
            "latency_ms": None,
            "configured": True,
            "pool": None,
            "error": "Redis connectivity check failed: ConnectionError",
        }

        with patch("app.core.redis.redis_manager.check_health", AsyncMock(return_value=unhealthy_payload)):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                response = await client.get("/health/redis")
                assert response.status_code == 503
                data = response.json()
                assert data["status"] == "unhealthy"
                assert data["reachable"] is False
                assert data["latency_ms"] is None
                assert "url" not in data

    @pytest.mark.asyncio
    async def test_general_health_endpoint_unaffected_by_redis_outage(self):
        """
        Proves core application isolation:
        GET /health remains HTTP 200 OK even when Redis is down.
        """
        unhealthy_payload = {
            "status": "unhealthy",
            "reachable": False,
            "latency_ms": None,
            "configured": True,
            "pool": None,
            "error": "Redis connectivity check failed: ConnectionError",
        }

        with patch("app.core.redis.redis_manager.check_health", AsyncMock(return_value=unhealthy_payload)):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                response = await client.get("/health")
                assert response.status_code == 200
                data = response.json()
                assert data["status"] == "ok"
                assert "maintenance" in data


# ==============================================================================
# 8. Live Redis Integration Test (Real Network / Socket Operations)
# ==============================================================================


class TestLiveRedisIntegration:
    """
    Live integration test against the real Redis service container (e.g. in CI or local Docker).
    When Redis is reachable at settings.REDIS_URL, executes actual end-to-end socket I/O.
    When Redis is not reachable (e.g. uncontainerized local test), cleanly skips with diagnostics.
    """

    @pytest.mark.asyncio
    async def test_live_redis_ping_write_read_delete_lifecycle(self):
        """
        Tests live Redis connectivity:
        1. Connects using REDIS_URL.
        2. Executes live PING.
        3. Writes a key in dedicated integration namespace.
        4. Reads and validates the key.
        5. Deletes the key and verifies cleanup.
        6. Closes the client and pool.
        """
        redis_url = getattr(settings, "REDIS_URL", "redis://localhost:6379/0")

        # Preliminary probe to determine if live Redis is reachable
        try:
            pool = ConnectionPool.from_url(
                redis_url,
                max_connections=5,
                socket_timeout=1.0,
                socket_connect_timeout=1.0,
            )
            client = aioredis.Redis(connection_pool=pool)
            await asyncio.wait_for(client.ping(), timeout=1.0)
        except Exception as exc:
            if 'client' in locals():
                if hasattr(client, "aclose"):
                    await client.aclose()
                else:
                    await client.close()
            if 'pool' in locals():
                await pool.disconnect()
            pytest.skip(
                f"Live Redis service is not available at {mask_redis_url(redis_url)} ({type(exc).__name__}: {exc}). "
                "Integration test cleanly skipped in offline local environment."
            )

        try:
            # 1. PING
            pong = await client.ping()
            assert pong is True

            # 2. Write key with explicit TTL (60s) in dedicated integration namespace
            test_key = build_global_redis_key("integration_test", f"probe_{uuid.uuid4().hex}")
            test_val = b"eduintel_phase6_live_payload"
            await client.set(test_key, test_val, ex=60)

            # 3. Read key
            retrieved = await client.get(test_key)
            assert retrieved == test_val

            # 4. Delete key
            deleted = await client.delete(test_key)
            assert deleted == 1

            # 5. Verify deletion
            exists = await client.exists(test_key)
            assert exists == 0
        finally:
            # 6. Teardown
            if hasattr(client, "aclose"):
                await client.aclose()
            else:
                await client.close()
            await pool.disconnect()

    @pytest.mark.asyncio
    async def test_live_redis_manager_end_to_end(self):
        """Tests RedisManager and /health/redis probe end-to-end against live Redis if available."""
        redis_url = getattr(settings, "REDIS_URL", "redis://localhost:6379/0")

        test_manager = RedisManager()
        try:
            await test_manager.initialize()
            if not test_manager.is_reachable:
                pytest.skip(
                    f"Live Redis service not reachable at {mask_redis_url(redis_url)}. "
                    "Skipping live manager integration test."
                )

            # Health probe against real service
            health = await test_manager.check_health()
            assert health["status"] == "healthy"
            assert health["reachable"] is True
            assert isinstance(health["latency_ms"], float)
            assert health["latency_ms"] >= 0.0
            assert health["pool"]["max_connections"] >= 1
            assert "url" not in health
        finally:
            await test_manager.close()
            assert test_manager.is_reachable is False
            assert test_manager.client is None
