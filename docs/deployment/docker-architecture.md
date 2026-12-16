# EduIntel AI — Docker & Container Architecture

This document specifies the containerization architecture, Dockerfiles, compose services, volume persistence, and networking topology for EduIntel AI on branch `develop/production-readiness`.

---

## 1. Container Topology & Compose Services

The production container deployment is orchestrated via root [`docker-compose.yml`](file:///home/dell/projects/eduIntel/docker-compose.yml):

```mermaid
flowchart TD
    subgraph HostPorts ["Host Port Bindings"]
        Port80["Port 80 (HTTP)"]
        Port443["Port 443 (HTTPS)"]
        Port5432["127.0.0.1:5432 (Postgres Internal)"]
    end

    subgraph ComposeNetwork ["Docker Default Bridge Network"]
        Frontend["frontend (caddy:2-alpine)<br><i>Serves SPA & Proxies /api/*</i>"]
        Backend["backend (python:3.12-slim)<br><i>FastAPI Uvicorn Port 8000</i>"]
        Dispatcher["dispatcher (python:3.12-slim)<br><i>OutboxDispatcher Daemon</i>"]
        Worker["worker (python:3.12-slim)<br><i>ARQ WorkerSettings Pool</i>"]
        Reaper["reaper (python:3.12-slim)<br><i>JobReaper Lease Recovery</i>"]
        Postgres["postgres (postgres:16)<br><i>Relational Database</i>"]
        Redis["redis (redis:7.2-alpine)<br><i>ARQ Queue, Limits & Heartbeats</i>"]
        Chroma["chromadb (chromadb/chroma:latest)<br><i>Vector DB Service</i>"]
    end

    subgraph Volumes ["Named Docker Volumes"]
        VolCaddy["caddy_data & caddy_config"]
        VolUploads["uploads (/app/uploads)"]
        VolChroma["chroma_data & chromadata"]
        VolPG["pgdata (/var/lib/postgresql/data)"]
        VolRedis["redis_data (/data)"]
    end

    Port80 --> Frontend
    Port443 --> Frontend
    Port5432 --> Postgres

    Frontend -->|"reverse_proxy backend:8000"| Backend
    Backend -->|"postgresql+asyncpg://"| Postgres
    Backend -->|"redis.asyncio"| Redis
    Backend -->|"HTTP Client"| Chroma
    Dispatcher -->|"fn_claim / fn_ack"| Postgres
    Dispatcher -->|"enqueue pointers & heartbeat"| Redis
    Worker -->|"fn_resolve & tenant RLS"| Postgres
    Worker -->|"consume ARQ & heartbeat"| Redis
    Worker -->|"HTTP / OCR / Vector Upsert"| Chroma
    Reaper -->|"fn_reap_stale / lost_queued"| Postgres
    Reaper -.->|"fail-soft heartbeat"| Redis

    Frontend --- VolCaddy
    Backend --- VolUploads
    Backend --- VolChroma
    Worker --- VolUploads
    Worker --- VolChroma
    Chroma --- VolChroma
    Postgres --- VolPG
    Redis --- VolRedis
```

---

## 2. Service Specifications

### 2.1. `frontend` Container
- **Source**: [`frontend/Dockerfile`](file:///home/dell/projects/eduIntel/frontend/Dockerfile) + [`frontend/.dockerignore`](file:///home/dell/projects/eduIntel/frontend/.dockerignore)
- **Base Image (Build)**: `node:22-slim` (`npm ci --include=dev`, supporting Vite 8 / Rolldown & build-time `VITE_API_URL`, `VITE_SENTRY_DSN`, `VITE_SENTRY_ENVIRONMENT`, `VITE_APP_RELEASE` args)
- **Base Image (Runtime)**: `caddy:2-alpine` (`92.9 MB` image size, built-in `HEALTHCHECK` on `:80`)
- **Build Stage**:
  ```dockerfile
  FROM node:22-slim AS build
  WORKDIR /app
  COPY package.json package-lock.json ./
  RUN npm ci --include=dev
  COPY . .
  RUN npm run build
  ```
- **Runtime Stage**: Copies `/app/dist` to `/usr/share/caddy` and configures `Caddyfile`.
- **Exposed Ports**: `80:80`, `443:443`.
- **Caddy Reverse Proxy Logic (`frontend/Caddyfile` dev & `frontend/Caddyfile.prod` prod — Step 8.3)**:
  - **Local HTTP (`frontend/Caddyfile`):** Adds `encode zstd gzip`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy`, strips `-Server`, blocks `/api/metrics*` (`404`), and configures `flush_interval -1` + `header_up X-Real-IP {remote_host}` on `/api/*`.
  - **Production TLS 1.3 (`frontend/Caddyfile.prod`):** Enforces `tls { protocols tls1.3 }`, ACME auto-HTTPS via `{$SITE_ADDRESS}` / `{$ACME_EMAIL}`, HSTS (`max-age=31536000; includeSubDomains; preload`), `Permissions-Policy`, Content Security Policy (allowing Google Fonts / Material Symbols / Sentry / `data:` & `blob:` previews with `frame-ancestors 'none'`), immutable `/assets/*` caching, JSON access logs, and `/api/metrics*` edge 404 blocking.

### 2.2b. Production Compose Overlay (`docker-compose.prod.yml` — Step 8.3)
Run via `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d`:
- Strips host `ports:` from `postgres` and `redis` (`ports: !reset []`) so persistence tiers remain private inside the Docker bridge network.
- Applies `restart: always`, `no-new-privileges:true`, log rotation (`json-file`, `10m` x `5`), `ENVIRONMENT=production` + `PREFLIGHT_STRICT_IN_PRODUCTION=true`, `service_healthy` startup ordering, and strict `mem_limit`/`cpus`/`pids_limit` bounds across all 8 services.

### 2.2. `backend` Container (Multi-Stage Non-Root + Google RE2 — Step 8.2 / `P8-02-01`)
- **Source**: [`backend/Dockerfile`](file:///home/dell/projects/eduIntel/backend/Dockerfile) + [`backend/.dockerignore`](file:///home/dell/projects/eduIntel/backend/.dockerignore)
- **Stage 1 (`builder` — `python:3.12-slim`)**: Installs `build-essential`, `gcc`, `g++`, `libpq-dev`, `libre2-dev`, and `pkg-config`; installs wheels into `/install` (including `google-re2==1.1.20261208`) and verifies `import re2` cleanly.
- **Stage 2 (`runtime` — `python:3.12-slim`)**: Installs runtime-only shared libraries (`tesseract-ocr`, `libpq5`, `libre2-11` — zero C compilers in final runtime image), creates non-root user `appuser` (UID/GID `10001`), copies `/install` and code cleanly, asserts `HAVE_RE2=True`, `'re2' in sys.modules`, and `validate_patterns_at_startup()` across all `52` guardrail patterns at build time, configures a `/health` `HEALTHCHECK`, and runs as `USER appuser`.
- **Entrypoint**: `uvicorn app.main:app --host 0.0.0.0 --port 8000`.
- **Environment**: Runtime secrets injected via AWS Secrets Manager / Vault or local `backend/.env` (`backend/.dockerignore` blocks `.env*`, `venv/`, `tests/`, `mlruns/`, `uploads/`, `chroma_data/` from entering build layers).
- **Mounts**:
  - `uploads:/app/uploads`: Persists uploaded homework photos and study PDFs.
  - `chroma_data:/app/chroma_data`: Persists local ChromaDB vector collections.
  - `./backend/app/ml/models:/app/app/ml/models`: Mounts pre-trained Ed25519-signed ML models.

### 2.3. `postgres` Container
- **Image**: `postgres:16`
- **Volume**: `pgdata:/var/lib/postgresql/data`
- **Port Mapping**: Bound strictly to `127.0.0.1:5432:5432` on the host to prevent public Internet exposure.

### 2.4. `chromadb` Container
- **Image**: `chromadb/chroma:latest`
- **Volume**: `chromadata:/chroma/chroma`
- **Networking**: Accessible only within internal Docker network by the backend and worker containers.

### 2.5. `redis` Container
- **Image**: `redis:7.2-alpine`
- **Command**: `redis-server --appendonly yes --appendfsync everysec --maxmemory 256mb --maxmemory-policy noeviction`
- **Volume**: `redis_data:/data`
- **Healthcheck**: `redis-cli ping` every 10s (`retries: 5`, `timeout: 5s`).
- **Networking**: Bound strictly to `127.0.0.1:6379:6379` on host.

### 2.6. Background Job Daemon Containers (`dispatcher`, `worker`, `reaper`)
Built from `./backend` sharing `backend/.env`:
- **`dispatcher`**: Runs `python -m app.jobs.dispatcher` under the isolated `eduintel_dispatcher` database role, polling `job_outbox` and publishing zero-trust pointers to Redis.
- **`worker`**: Runs `arq app.jobs.worker.WorkerSettings` under `eduintel_worker` with `uploads`, `chroma_data`, and `./backend/app/ml/models` mounts for OCR/RAG ingestion, email dispatch, and parent report generation.
- **`reaper`**: Runs `python -m app.jobs.reaper` under `eduintel_reaper` (`depends_on` Postgres + `redis: service_started`) to reclaim crashed worker leases and lost queued jobs even if Redis restarts.
- **Healthchecks (Phase 6.6)**: All three daemons run `python -m app.jobs.telemetry --check-role <dispatcher|worker|reaper>` (`interval: 30s`, `timeout: 5s`, `retries: 3`, `start_period: 30s`) validating fresh Redis liveness heartbeats.
- **Database Pool & Statement Budget (Step 7.6)**:
  - API (`backend`): `DB_POOL_SIZE=10`, `DB_MAX_OVERFLOW=5` (`15` max connections/worker), `DB_POOL_USE_LIFO=True`, `DB_STATEMENT_TIMEOUT_MS=30000`.
  - Daemons (`dispatcher`, `worker`, `reaper`): Configured via `JOB_DAEMON_DB_POOL_SIZE=5` and `JOB_DAEMON_DB_MAX_OVERFLOW=5` (`10` max connections/daemon), sharing `DB_STATEMENT_TIMEOUT_MS=30000` (`pool_use_lifo=True`). Combined single-host ceiling (`15 + 3×10 = 45` surge connections) stays comfortably inside PostgreSQL 16's default `max_connections=100`.

---

## 3. Data Volume Lifecycle & Backup Policy

| Volume Name | Storage Contents | Criticality | Backup Procedure |
|---|---|:---:|---|
| **`pgdata`** | PostgreSQL tables, users, marks, fees, audit logs, background jobs | 🔴 Critical | Logical `pg_dump` backup script executed daily. |
| **`redis_data`** | Ephemeral AOF buffer for in-flight operational keys | 🟡 Low (Ephemeral) | Reconstructed cleanly from PostgreSQL (`JobReaper` + outbox) on restart. |
| **`uploads`** | Raw PDF study notes, student homework photos | 🔴 Critical | Tar archive backup synchronized to external storage. |
| **`chroma_data`**| ChromaDB HNSW vector indices | 🟡 Medium | Snapshot directory or regenerate from `study_materials`. |
| **`caddy_data`** | Let's Encrypt TLS certificates and private keys | 🟡 Medium | Persisted across container restarts to avoid TLS rate limits. |

---

## 4. Operational Container Commands

### 2.7. Observability & Alerting Stack Profile (`--profile observability` — Step 7.5 & Step 8.4)
Optional local observability containers live in [`docker-compose.yml`](file:///home/dell/projects/eduIntel/docker-compose.yml) behind `profiles: ["observability"]` so standard application runs remain minimal:
- **`jaeger` (`jaegertracing/all-in-one:1.62.0`)**: Receives OTLP trace spans via `otel-collector` and serves the trace UI strictly on `127.0.0.1:16686`.
- **`otel-collector` (`otel/opentelemetry-collector-contrib:0.114.0`)**: Listens internally on OTLP gRPC `4317` and HTTP `4318` using [`observability/otel-collector/config.yaml`](file:///home/dell/projects/eduIntel/observability/otel-collector/config.yaml).
- **`prometheus` (`prom/prometheus:v2.55.1`)**: Scrapes `backend:8000/metrics` (`15s` interval) using [`observability/prometheus/prometheus.yml`](file:///home/dell/projects/eduIntel/observability/prometheus/prometheus.yml) + `alerts.yml` (with [`prometheus.prod.yml`](file:///home/dell/projects/eduIntel/observability/prometheus/prometheus.prod.yml) supplying Bearer scrape auth in production), forwards firing alerts to `alertmanager:9093`, persists TSDB blocks in `prometheus_data`, and binds UI to `127.0.0.1:9090`.
- **`alertmanager` (`prom/alertmanager:v0.27.0` — Step 8.4)**: Evaluates routing (`critical-oncall` / `ops-warnings`) and outage inhibition rules from [`observability/alertmanager/alertmanager.yml`](file:///home/dell/projects/eduIntel/observability/alertmanager/alertmanager.yml), persisting silences/state in `alertmanager_data` and binding UI strictly to `127.0.0.1:9093`.
- **`grafana` (`grafana/grafana:11.3.0`)**: Auto-provisions Prometheus + Jaeger datasources and 8 dashboards from `observability/grafana/`, persisting state in `grafana_data` and binding UI to `127.0.0.1:3001:3000`.

```bash
# Build and launch all core containers in detached mode
docker compose up -d --build

# Launch core containers + local OTel Collector, Jaeger, Prometheus, and Grafana
docker compose --profile observability up -d

# View real-time logs across all services
docker compose logs -f

# Inspect container health and resource utilization
docker compose ps
docker stats

# Execute bash inside the running backend container
docker compose exec backend bash

# Validate production runtime secrets & configuration fail-closed before launching containers
docker compose exec backend python -m app.core.preflight --strict --json

# Stop all containers safely preserving volume data
docker compose down
```

