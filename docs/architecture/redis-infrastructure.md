# Redis Infrastructure & Operational Connection Management

## 1. Architectural Role and Invariants

In EduIntel, **PostgreSQL is the sole durable source of truth** for all institutional data, student records, audit logs, financial transactions, AI token ledgers, and job definitions.

Redis serves strictly as an **ephemeral and operational infrastructure tier**. Across Phase 6 (Steps `6.1`–`6.6`), Redis provides:
- Background task queue transport (`arq:queue`) carrying zero-trust pointers `{job_id, dispatch_token, dispatch_generation}` dispatched from PostgreSQL's transactional outbox (`OutboxDispatcher`).
- Distributed multi-worker sliding-window rate limiting (`DistributedRateLimiter` ZSETs across `/auth/*`, `/rag/query`, `/ocr/extract`, `/ml/worksheet/generate`, `/agents/*`).
- Atomic per-institution concurrent AI stream reservations (`InstitutionalStreamManager` enforcing a 10-stream cap across workers with Lua scripts, `reservation_token` fencing, and finite `PEXPIRE` leases).
- Single-shard fenced operational coordination locks (`DistributedCoordinationLock`) and best-effort external service circuit-breaker state synchronization (`gemini_llm`, `groq_llm`, `gemini_embeddings`, `smtp_delivery`).
- TTL-bounded daemon liveness heartbeats (`worker_health:{role}:{instance_id}`), ARQ queue depth inspection (`ZCARD`), and low-cardinality worker metrics hashes (`worker_metrics:*`).

### Invariants:
1. **No Durable State in Redis:** If Redis restarts, experiences network partition, or undergoes failover, zero accepted business transactions or financial ledger entries are lost.
2. **Fail-Soft Degradation:** Redis unavailability on application boot or during runtime must never crash unrelated core application requests. The FastAPI service initializes with a non-fatal warning when Redis is down.
3. **Auto-Recovery Without Restart:** When an offline Redis instance recovers, the client manager seamlessly restores operational connectivity on subsequent requests without requiring an application or worker process restart.
4. **Mandatory Key Namespacing:**
   - **Tenant-Scoped Keys:**
     ```text
     eduintel:{environment}:{institution_id}:{domain}:{key}
     ```
   - **Platform Global Keys:**
     ```text
     eduintel:{environment}:global:{domain}:{key}
     ```
   Unscoped or ambiguously scoped keys are strictly rejected at the key builder level.
5. **Zero Credential or Topology Leakage:** Redis connection strings, passwords, hostnames, and ports are never exposed in external API responses, including health check probes. Credentials are masked (`mask_redis_url`) across all internal log outputs.

---

## 2. Local Development Setup

Redis 7.2 Alpine is defined as a containerized service within `docker-compose.yml`.

### Running Redis
To start the local Redis instance:
```bash
docker compose up -d redis
```

### Inspecting Liveness
Verify that the container is running and healthy:
```bash
docker compose ps redis
docker compose exec redis redis-cli ping
# Expected output: PONG
```

### Local Dev Defaults
- **Image:** `redis:7.2-alpine`
- **Host Binding:** `127.0.0.1:6379` (loopback only, preventing accidental external exposure)
- **Persistence:** Append-Only File (`--appendonly yes --appendfsync everysec`)
- **Memory Limit:** 256MB (`--maxmemory 256mb`)
- **Eviction Policy:** `noeviction` (prevents silent job/lock eviction; jobs fail explicitly rather than dropping silently)
- **Volume:** `redis_data` mounted at `/data`

---

## 3. Configuration & Environment Variables

All Redis parameters are centralized in `backend/app/core/config.py` using Pydantic Settings.

| Setting | Default | Description |
|---|---|---|
| `REDIS_URL` | `redis://localhost:6379/0` | Connection URL. Schemes allowed: `redis://`, `rediss://`, `unix://`. |
| `REDIS_MAX_CONNECTIONS` | `20` | Maximum connection pool size per application process. |
| `REDIS_SOCKET_TIMEOUT_SECONDS` | `2.0` | Socket read/write timeout in seconds. |
| `REDIS_CONNECT_TIMEOUT_SECONDS` | `2.0` | Socket connection establishment timeout in seconds. |
| `REDIS_HEALTH_CHECK_INTERVAL_SECONDS` | `30` | In-pool keepalive ping interval in seconds. |
| `REDIS_RETRY_ON_TIMEOUT` | `True` | Automatically retry idempotent commands on socket timeout. |

### Overriding Settings
In your `backend/.env` file or container environment:
```env
REDIS_URL=redis://:strong_password@redis-server:6379/0
REDIS_MAX_CONNECTIONS=50
REDIS_SOCKET_TIMEOUT_SECONDS=1.5
REDIS_CONNECT_TIMEOUT_SECONDS=1.5
```

---

## 4. Operational Health Probes (`GET /health/redis` & `GET /health/workers`)

The backend exposes unauthenticated, credential-safe operational probes at `GET /health/redis` (and companion `GET /health/workers` described in [`docs/operations/observability.md`](../operations/observability.md)).

To prevent internal network topology disclosure, endpoints return **only operational status, pool metrics, label-free coordination counters, circuit-breaker snapshots, and sanitized daemon heartbeats**. Hostnames, IP addresses, ports, credentials, and raw connection strings are strictly excluded.

### Healthy Response (`GET /health/redis`, HTTP 200)
When Redis is reachable and responsive:
```json
{
  "status": "healthy",
  "reachable": true,
  "latency_ms": 1.15,
  "configured": true,
  "pool": {
    "max_connections": 20,
    "in_use": 1,
    "available": 19
  },
  "error": null,
  "coordination": {
    "stream_reservations_acquired_total": 0,
    "stream_failsoft_fallbacks_total": 0,
    "rate_limit_allowed_total": 0,
    "rate_limit_blocked_total": 0
  },
  "circuits": {
    "gemini_llm": {"state": "closed", "failure_count": 0},
    "groq_llm": {"state": "closed", "failure_count": 0},
    "gemini_embeddings": {"state": "closed", "failure_count": 0},
    "smtp_delivery": {"state": "closed", "failure_count": 0}
  }
}
```

### Degraded Response (HTTP 503)
When Redis is unreachable, timing out, or uninitialized:
```json
{
  "status": "unhealthy",
  "reachable": false,
  "latency_ms": null,
  "configured": true,
  "pool": null,
  "error": "Redis connectivity check failed: ConnectionError",
  "coordination": {},
  "circuits": {}
}
```

### Core Application Independence
The general application health check `GET /health` tests core web server liveness and returns HTTP 200 independently of Redis operational status. A transient Redis outage will report `unhealthy` on `/health/redis` (triggering infrastructure alerts) while allowing HTTP requests that do not require Redis to continue operating without interruption.

---

## 5. Development vs. Production Considerations

| Concern | Local Development | Production Environment |
|---|---|---|
| **Topology** | Single standalone Redis container | High-Availability Managed Cluster (e.g. AWS ElastiCache, GCP Cloud Memorystore) or Redis Sentinel |
| **Transport Encryption** | Plaintext `redis://` on loopback | Encrypted in transit via `rediss://` (TLS/SSL) |
| **Authentication** | None (default local loopback) | Strong password / IAM Token authentication |
| **Max Memory** | 256MB | Sized based on peak job queue volume and rate limiter key density (e.g. 2GB - 8GB) |
| **Eviction Policy** | `noeviction` | `noeviction` (crucial: queue tasks must never be silently dropped under memory pressure) |
| **Persistence** | AOF everysec | AOF everysec + periodic RDB snapshots for rapid disaster recovery |
| **Connection Pooling** | 20 connections per uvicorn worker | Sized proportionally to worker concurrency and max client limits (`maxclients`) |
| **WS Pub/Sub & Presence (Phase 9 Step 9.3)** | 1 dedicated `socket_timeout=None` `PSUBSCRIBE` client + `PEXPIRE` ZSET presence | Isolated non-timeout subscriber per API pod + `eduintel:{env}:{inst}:ws_presence:*` TTL-bounded ZSETs + fail-soft local fallback |
