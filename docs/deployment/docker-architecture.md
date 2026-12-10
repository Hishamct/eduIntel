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
- **Source**: [`frontend/Dockerfile`](file:///home/dell/projects/eduIntel/frontend/Dockerfile)
- **Base Image (Build)**: `node:20-slim`
- **Base Image (Runtime)**: `caddy:2-alpine`
- **Build Stage**:
  ```dockerfile
  FROM node:20-slim AS build
  WORKDIR /app
  COPY package.json package-lock.json ./
  RUN npm ci
  COPY . .
  ARG VITE_API_URL=/api
  ENV VITE_API_URL=$VITE_API_URL
  RUN npm run build
  ```
- **Runtime Stage**: Copies `/app/dist` to `/usr/share/caddy` and configures `Caddyfile`.
- **Exposed Ports**: `80:80`, `443:443`.
- **Caddy Reverse Proxy Logic** ([`frontend/Caddyfile`](file:///home/dell/projects/eduIntel/frontend/Caddyfile)):
  ```caddyfile
  :80 {
      handle /api/* {
          uri strip_prefix /api
          reverse_proxy backend:8000
      }
      handle {
          root * /usr/share/caddy
          try_files {path} /index.html
          file_server
      }
  }
  ```

### 2.2. `backend` Container
- **Source**: [`backend/Dockerfile`](file:///home/dell/projects/eduIntel/backend/Dockerfile)
- **Base Image**: `python:3.12-slim`
- **OS Dependencies**: Installs `tesseract-ocr`, `libpq-dev`, and `gcc` for OCR and C extensions.
- **Entrypoint**: `uvicorn app.main:app --host 0.0.0.0 --port 8000`.
- **Environment**: Injects `backend/.env` file.
- **Mounts**:
  - `uploads:/app/uploads`: Persists uploaded homework photos and study PDFs.
  - `chroma_data:/app/chroma_data`: Persists local ChromaDB vector collections.
  - `./backend/app/ml/models:/app/app/ml/models`: Mounts pre-trained XGBoost JSON models.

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

```bash
# Build and launch all containers in detached mode
docker compose up -d --build

# View real-time logs across all services
docker compose logs -f

# Inspect container health and resource utilization
docker compose ps
docker stats

# Execute bash inside the running backend container
docker compose exec backend bash

# Stop all containers safely preserving volume data
docker compose down
```

