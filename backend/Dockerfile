# syntax=docker/dockerfile:1

# ==============================================================================
# Stage 1: Builder — Compiles Python wheels and native C/C++ extensions (incl. RE2)
# ==============================================================================
FROM python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    gcc \
    g++ \
    libpq-dev \
    libre2-dev \
    pkg-config \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

# Build-time verification: guarantee Google RE2 wheel/extension is importable
RUN PYTHONPATH=/install/lib/python3.12/site-packages python -c \
    "import re2, sys; assert 're2' in sys.modules; print('builder re2 verified:', re2.__file__)"

# ==============================================================================
# Stage 2: Runtime — Minimal non-root image with ZERO compilers & verified RE2
# ==============================================================================
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/usr/local/bin:${PATH}"

WORKDIR /app

# Runtime-only OS shared libraries (tesseract OCR, libpq5, libre2-11; NO gcc/g++)
RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    libpq5 \
    libre2-11 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin appuser

COPY --from=builder /install /usr/local
COPY --chown=appuser:appuser app ./app
COPY --chown=appuser:appuser alembic.ini ./alembic.ini
COPY --chown=appuser:appuser alembic ./alembic

RUN mkdir -p /app/uploads /app/chroma_data \
    && chown -R appuser:appuser /app/uploads /app/chroma_data

# Fail-fast build assertion: verify HAVE_RE2=True, sys.modules['re2'], and 52+ guardrail patterns
# Ephemeral build-check env vars apply solely to this transient RUN command (never stored in image ENV layers).
RUN ENVIRONMENT=testing \
    DATABASE_URL=postgresql+asyncpg://build:build@localhost:5432/build \
    JWT_SECRET_KEY=build-time-validation-only-ephemeral-key \
    GEMINI_API_KEY=build \
    GROQ_API_KEY=build \
    SMTP_HOST=localhost \
    SMTP_USER=build \
    SMTP_PASSWORD=build \
    EMAIL_FROM=build@localhost.test \
    python -c "\
import sys; \
from app.guardrails import redos_guard as rg; \
assert rg.HAVE_RE2 is True, 'HAVE_RE2 must be True in production image'; \
assert 're2' in sys.modules, 're2 must be loaded in sys.modules'; \
rg.validate_patterns_at_startup(); \
print('runtime re2 verified:', rg.get_regex_engine_status())"

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"]

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
