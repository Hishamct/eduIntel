# EduIntel AI — Local Development Setup Guide

This guide provides step-by-step instructions for configuring and running the complete EduIntel AI development environment on a local Linux or WSL2 Ubuntu workstation on branch `develop/production-readiness`.

---

## 1. Prerequisites & Tooling

Ensure the following tools are installed on your host system:

| Tool | Required Version | Verification Command | Installation Instructions |
|---|---|---|---|
| **Python** | 3.12+ | `python3 --version` | `sudo apt install python3.12 python3.12-venv python3-pip` |
| **Node.js** | 20+ (with npm) | `node --version && npm --version` | NodeSource or `nvm install 20` |
| **Docker** | 24+ | `docker --version` | Standard Docker Engine installation |
| **Docker Compose**| v2+ | `docker compose version` | Bundled with Docker Engine |
| **Tesseract OCR** | 5+ | `tesseract --version` | `sudo apt install tesseract-ocr libtesseract-dev` |
| **Git** | 2.40+ | `git --version` | `sudo apt install git` |

---

## 2. Environment Configuration

### 2.1. Clone Repository & Switch Branch
```bash
git clone https://github.com/your-org/eduintel.git
cd eduintel
git checkout develop/production-readiness
```

### 2.2. Backend & Frontend Environment Templates (`.env.example`)
Canonical zero-secret templates are checked into source control:
- [`backend/.env.example`](../../backend/.env.example) — copy to `backend/.env` for local development.
- [`backend/.env.production.example`](../../backend/.env.production.example) — AWS Secrets Manager / Vault production runtime contract (validated by `python -m app.core.preflight --strict`).
- [`frontend/.env.example`](../../frontend/.env.example) — Vite build/runtime public variables (`VITE_API_URL`, `VITE_SENTRY_DSN`).

```bash
cp backend/.env.example backend/.env
```

Key configuration sections in `backend/.env`:

```env
# Relational Database (PostgreSQL 16 via Docker Compose)
DATABASE_URL=postgresql+asyncpg://eduintel:eduintel_dev@localhost:5432/eduintel

# Database Connection Pooling & Safety Guardrails (ADR-0002 & Phase 7.6)
DB_POOL_SIZE=10
DB_MAX_OVERFLOW=5
DB_POOL_TIMEOUT=30
DB_POOL_RECYCLE=1800
DB_POOL_PRE_PING=True
DB_POOL_USE_LIFO=True
DB_STATEMENT_TIMEOUT_MS=30000
JOB_DAEMON_DB_POOL_SIZE=5
JOB_DAEMON_DB_MAX_OVERFLOW=5
DB_ECHO=False
MAINTENANCE_FLAG_PATH=/tmp/eduintel_maintenance.flag

# Phase 7 Observability (All fail-soft disabled in offline dev/tests unless enabled)
OTEL_ENABLED=False
PROMETHEUS_METRICS_ENABLED=True
SENTRY_ENABLED=False
LANGFUSE_ENABLED=False
LANGFUSE_LOG_CONTENT=False

# Authentication & Security
JWT_SECRET_KEY=development_jwt_secret_key_change_in_production_min_32_chars
JWT_ALGORITHM=HS256
ACCESS_TOKEN_EXPIRE_MINUTES=43200

# Artificial Intelligence & LLM Providers
GEMINI_API_KEY=your_google_gemini_api_key_here
GROQ_API_KEY=your_groq_api_key_here

# Local Upload & Storage Paths
UPLOAD_DIR=uploads/
CHROMA_PERSIST_DIR=chroma_data/
```

> [!WARNING]
> Never commit `backend/.env` to source control. It is ignored by `.gitignore`.

---

## 3. Launching Local Services

### Step 1: Start PostgreSQL & Redis via Docker Compose
From the repository root (`docker-compose.yml`):
```bash
docker compose up -d postgres redis

# Verify PostgreSQL (:5432) and Redis (:6379) are running cleanly
docker compose ps
```

### Step 2: Initialize Python Virtual Environment
```bash
cd backend
python3 -m venv venv
source venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

### Step 3: Run Database Migrations
Apply all 35 Alembic migrations (revisions 0001 through 0035) to construct the database schema:
```bash
alembic upgrade head

# Verify active revision reaches head
alembic current
# Expected: f6a7b8c9d0e1 (head)
```

> [!NOTE]
> **Role Privilege Startup Check:** On startup, `verify_unprivileged_db_user()` inspects the active database connection. In `development` mode, if the local role has superuser or createdb privileges, a descriptive warning is logged without aborting startup. In `production` mode, the check remains strictly fail-closed to guarantee that Row-Level Security cannot be bypassed.

To verify bidirectional migration reversibility in an isolated ephemeral database:
```bash
../scripts/verify_migrations.sh
```

### Step 4: Seed Development Data (Optional)
If you wish to populate initial test users and sample class data:
```bash
python -m app.core.seed_data
```

### Step 5: Start FastAPI Backend Development Server
```bash
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```
- API Base: `http://localhost:8000`
- Interactive Swagger UI: `http://localhost:8000/docs`
- ReDoc UI: `http://localhost:8000/redoc`

### Step 6: Backup, Disaster Recovery & Smoke CLI Tools
Capture a consistent, authenticated, multi-engine backup bundle:
```bash
../scripts/backup.sh
```

Execute an isolated disaster recovery drill into the disposable sandbox on port 5433:
```bash
../scripts/restore.sh
```

Run zero-mutation HTTP readiness checks against a running backend (or Caddy edge):
```bash
python3 ../scripts/prod_smoke_test.py --base-url http://127.0.0.1:8000
```

---

## 4. Frontend Application Setup

In a new terminal window:

```bash
cd frontend

# Install Node dependencies
npm install

# Start Vite development server
npm run dev
```
- Frontend Web App: `http://localhost:5173`
- Default Vite proxy forwards `/api/*` requests to `http://localhost:8000`.

---

## 5. Verification Checklist

Run through these checks to ensure your local installation is fully functional:

- [ ] `curl http://localhost:8000/health` returns `{"status": "healthy", "latency_ms": ..., "pool": {...}}`.
- [ ] Swagger docs load at `http://localhost:8000/docs` with all endpoints listed.
- [ ] Login screen opens at `http://localhost:5173/login`.
- [ ] Tests run successfully:
  ```bash
  cd backend
  pytest tests/ -v
  # Expected: 540 passed (100% PASS across 23 test suites)
  ```

---

## 6. Common Troubleshooting

### Issue: Port 5432 already in use
- **Cause**: A local PostgreSQL system service is already running on port 5432.
- **Fix**: Either stop the host service (`sudo systemctl stop postgresql`) or change the mapped port in `backend/docker-compose.yml` (e.g. `"5434:5432"`) and update `DATABASE_URL` in `.env`.

### Issue: `ModuleNotFoundError: No module named 'tesseract'`
- **Cause**: Missing system library for OCR.
- **Fix**: Install Tesseract OCR: `sudo apt install tesseract-ocr`.

