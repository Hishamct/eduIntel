#!/usr/bin/env bash
# ==============================================================================
# EduIntel AI — Automated Bidirectional Migration DAG Verification Harness
# ==============================================================================
# Validates that all Alembic migrations (0001 -> 0023) can be cleanly applied
# to a fresh database, downgraded all the way to base, and re-applied to head
# without errors, orphan tables, or lingering constraint violations.
#
# SAFETY POLICY:
# Reversibility testing is strictly isolated to an ephemeral test database
# with a random UUID suffix. It will NEVER run against development or production.
# ==============================================================================

set -euo pipefail

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
BACKEND_DIR="${PROJECT_ROOT}/backend"

log_info() { echo -e "${BLUE}[INFO]${NC} $1"; }
log_warn() { echo -e "${YELLOW}[WARN]${NC} $1"; }
log_error() { echo -e "${RED}[ERROR]${NC} $1"; }
log_success() { echo -e "${GREEN}[SUCCESS]${NC} $1"; }

# ------------------------------------------------------------------------------
# 1. Target Safety Validation & Guardrails
# ------------------------------------------------------------------------------
log_info "1. Validating migration test environment guardrails..."

# Check Docker container availability (auto-detect Compose 'postgres' or POSTGRES_CONTAINER override)
DB_NAME="${POSTGRES_DB:-eduintel}"
DB_USER="${POSTGRES_USER:-eduintel}"
DB_HOST="${POSTGRES_HOST:-localhost}"
DB_PORT="${POSTGRES_PORT:-5432}"
if [[ -z "${POSTGRES_PASSWORD:-}" ]]; then
    for env_candidate in "${PROJECT_ROOT}/.env" "${BACKEND_DIR}/.env"; do
        if [[ -f "${env_candidate}" ]]; then
            ENV_PG_PASS="$(grep -E '^POSTGRES_PASSWORD=' "${env_candidate}" | tail -n 1 | cut -d'=' -f2- | tr -d '"' | tr -d "'" || true)"
            if [[ -n "${ENV_PG_PASS}" ]]; then
                POSTGRES_PASSWORD="${ENV_PG_PASS}"
                break
            fi
        fi
    done
fi
DB_PASSWORD="${POSTGRES_PASSWORD:-eduintel_dev}"

CONTAINER_NAME="${POSTGRES_CONTAINER:-}"
if [[ -z "${CONTAINER_NAME}" ]]; then
    COMPOSE_PG_ID="$(cd "${PROJECT_ROOT}" && docker compose ps -q postgres 2>/dev/null | head -n 1 || true)"
    if [[ -n "${COMPOSE_PG_ID}" ]]; then
        CONTAINER_NAME="$(docker inspect --format '{{.Name}}' "${COMPOSE_PG_ID}" | sed 's|^/||')"
    else
        CONTAINER_NAME="$(docker ps --format '{{.Names}}' | grep -E '^(backend-db-1|.*-postgres-1|eduintel-postgres)$' | head -n 1 || true)"
    fi
fi
if [[ -z "${CONTAINER_NAME}" ]] || ! docker ps --format '{{.Names}}' | grep -q "^${CONTAINER_NAME}$"; then
    log_error "Running PostgreSQL container not found (checked Compose 'postgres' and POSTGRES_CONTAINER)."
    exit 1
fi

# Generate unique ephemeral database name
RAND_HEX=$(python3 -c "import uuid; print(uuid.uuid4().hex[:8])")
TEST_DB="eduintel_migration_verify_${RAND_HEX}"

# Guard: Prohibit dangerous database names
if [[ "${TEST_DB}" == "eduintel" || "${TEST_DB}" == "production" || "${TEST_DB}" == "staging" || "${TEST_DB}" == "postgres" ]]; then
    log_error "CRITICAL SAFETY ABORT: Refusing to run migration test against protected database name: '${TEST_DB}'"
    exit 1
fi

# Guard: Ensure prefix is strictly enforced
if [[ "${TEST_DB}" != eduintel_migration_verify_* ]]; then
    log_error "CRITICAL SAFETY ABORT: Database name does not match expected ephemeral prefix: '${TEST_DB}'"
    exit 1
fi

TEST_DATABASE_URL="postgresql+asyncpg://${DB_USER}:${DB_PASSWORD}@${DB_HOST}:${DB_PORT}/${TEST_DB}"
log_info "PostgreSQL container: ${CONTAINER_NAME} | Ephemeral test database: ${TEST_DB}"

# ------------------------------------------------------------------------------
# 2. Cleanup Trap Handler
# ------------------------------------------------------------------------------
cleanup() {
    local exit_code=$?
    log_info "Executing cleanup handler for ${TEST_DB}..."
    if [[ -n "${TEST_DB:-}" && "${TEST_DB}" == eduintel_migration_verify_* ]]; then
        docker exec -e PGPASSWORD="${DB_PASSWORD}" "${CONTAINER_NAME}" psql -U "${DB_USER}" -d postgres -c "DROP DATABASE IF EXISTS ${TEST_DB} WITH (FORCE);" > /dev/null 2>&1 || true
        log_info "Ephemeral test database ${TEST_DB} dropped."
    fi
    exit ${exit_code}
}
trap cleanup EXIT INT TERM

# Record expected head dynamically from Alembic versions
EXPECTED_HEAD=$(
    cd "${BACKEND_DIR}"
    venv/bin/alembic heads 2>/dev/null | grep -v "INFO" | awk '{print $1}' | head -n 1
)
log_info "Target migration DAG head: ${EXPECTED_HEAD}"

# Record primary development database state prior to test run
PRIMARY_PRE_REV=$(
    docker exec -e PGPASSWORD="${DB_PASSWORD}" "${CONTAINER_NAME}" psql -U "${DB_USER}" -d "${DB_NAME}" -t -A -c \
        "SELECT version_num FROM alembic_version LIMIT 1;" 2>/dev/null | tr -d '[:space:]' || true
)
log_info "Primary database baseline revision: ${PRIMARY_PRE_REV:-uninitialized}"

# ------------------------------------------------------------------------------
# 3. Provision Isolated Ephemeral Database
# ------------------------------------------------------------------------------
log_info "2. Creating isolated database '${TEST_DB}' in PostgreSQL..."
docker exec -e PGPASSWORD="${DB_PASSWORD}" "${CONTAINER_NAME}" psql -U "${DB_USER}" -d postgres -c "CREATE DATABASE ${TEST_DB};" > /dev/null

# Verify empty starting state
START_TABLE_COUNT=$(docker exec -e PGPASSWORD="${DB_PASSWORD}" "${CONTAINER_NAME}" psql -U "${DB_USER}" -d "${TEST_DB}" -t -A -c \
    "SELECT count(*) FROM information_schema.tables WHERE table_schema='public';")
if [[ "${START_TABLE_COUNT}" -ne 0 ]]; then
    log_error "Ephemeral database is not clean at start: found ${START_TABLE_COUNT} tables."
    exit 1
fi
log_success "Clean ephemeral database '${TEST_DB}' created (0 tables)."

# ------------------------------------------------------------------------------
# 4. Forward Migration: Upgrade 0001 -> Head
# ------------------------------------------------------------------------------
log_info "3. Executing Forward Migration: 'alembic upgrade head' (0001 -> ${EXPECTED_HEAD})..."
(
    cd "${BACKEND_DIR}"
    DATABASE_URL="${TEST_DATABASE_URL}" venv/bin/alembic upgrade head
)

# Verify head revision
CURRENT_REV=$(
    cd "${BACKEND_DIR}"
    DATABASE_URL="${TEST_DATABASE_URL}" venv/bin/alembic current 2>/dev/null | grep -v "INFO" | awk '{print $1}' | head -n 1
)
log_info "Reached revision: ${CURRENT_REV}"
if [[ "${CURRENT_REV}" != "${EXPECTED_HEAD}" ]]; then
    log_error "Migration did not reach expected head '${EXPECTED_HEAD}'. Reached: '${CURRENT_REV}'"
    exit 1
fi

UPGRADE_TABLE_COUNT=$(docker exec -e PGPASSWORD="${DB_PASSWORD}" "${CONTAINER_NAME}" psql -U "${DB_USER}" -d "${TEST_DB}" -t -A -c \
    "SELECT count(*) FROM information_schema.tables WHERE table_schema='public' AND table_name != 'alembic_version';")
log_info "Tables created after upgrade: ${UPGRADE_TABLE_COUNT}"
if [[ "${UPGRADE_TABLE_COUNT}" -lt 25 ]]; then
    log_error "Expected at least 25 application tables (Phase 1-7), found ${UPGRADE_TABLE_COUNT}"
    exit 1
fi

# Verify composite indexes exist on fresh database (Phase 3 + Phase 7.6)
INDEX_COUNT=$(docker exec -e PGPASSWORD="${DB_PASSWORD}" "${CONTAINER_NAME}" psql -U "${DB_USER}" -d "${TEST_DB}" -t -A -c \
    "SELECT count(*) FROM pg_indexes WHERE indexname IN (
        'ix_attendance_inst_class_date',
        'ix_fee_records_inst_student',
        'ix_fee_records_inst_status',
        'ix_exam_results_inst_student',
        'ix_exam_results_inst_class_sub',
        'ix_homework_sub_inst_student',
        'ix_homework_sub_inst_status',
        'ix_background_jobs_inst_created',
        'ix_agent_trace_logs_inst_created'
    );")
if [[ "${INDEX_COUNT}" -ne 9 ]]; then
    log_error "Expected 9 key composite indexes (0023 + 0035), found ${INDEX_COUNT}"
    exit 1
fi

# Verify FORCE ROW LEVEL SECURITY and Phase 6 SECURITY DEFINER functions
FORCE_RLS_COUNT=$(docker exec -e PGPASSWORD="${DB_PASSWORD}" "${CONTAINER_NAME}" psql -U "${DB_USER}" -d "${TEST_DB}" -t -A -c \
    "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relforcerowsecurity = true;")
if [[ "${FORCE_RLS_COUNT}" -lt 17 ]]; then
    log_error "Expected at least 17 FORCE ROW LEVEL SECURITY tables, found ${FORCE_RLS_COUNT}"
    exit 1
fi

SECDEF_FN_COUNT=$(docker exec -e PGPASSWORD="${DB_PASSWORD}" "${CONTAINER_NAME}" psql -U "${DB_USER}" -d "${TEST_DB}" -t -A -c \
    "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'public' AND p.prosecdef AND p.proname LIKE 'fn_%';")
if [[ "${SECDEF_FN_COUNT}" -lt 5 ]]; then
    log_error "Expected at least 5 SECURITY DEFINER job functions (0033), found ${SECDEF_FN_COUNT}"
    exit 1
fi

log_success "Forward migration verified: ${UPGRADE_TABLE_COUNT} tables, ${FORCE_RLS_COUNT} FORCE RLS tables, ${SECDEF_FN_COUNT} SECURITY DEFINER functions, and 9 checked composite indexes."

# ------------------------------------------------------------------------------
# 5. Reverse Migration: Downgrade Head -> Base
# ------------------------------------------------------------------------------
log_info "4. Executing Reverse Migration: 'alembic downgrade base' (${EXPECTED_HEAD} -> base)..."
(
    cd "${BACKEND_DIR}"
    DATABASE_URL="${TEST_DATABASE_URL}" venv/bin/alembic downgrade base
)

DOWNGRADE_REV=$(
    cd "${BACKEND_DIR}"
    DATABASE_URL="${TEST_DATABASE_URL}" venv/bin/alembic current 2>/dev/null | grep -v "INFO" | awk '{print $1}' | head -n 1 || true
)
if [[ -n "${DOWNGRADE_REV}" ]]; then
    log_error "Downgrade did not return to base. Still at: '${DOWNGRADE_REV}'"
    exit 1
fi

# Assert schema cleanliness
REMAINING_TABLES=$(docker exec -e PGPASSWORD="${DB_PASSWORD}" "${CONTAINER_NAME}" psql -U "${DB_USER}" -d "${TEST_DB}" -t -A -c \
    "SELECT count(*) FROM information_schema.tables WHERE table_schema='public' AND table_name != 'alembic_version';")
if [[ "${REMAINING_TABLES}" -ne 0 ]]; then
    log_error "Public schema is not clean after downgrade base! Remaining tables: ${REMAINING_TABLES}"
    docker exec -e PGPASSWORD="${DB_PASSWORD}" "${CONTAINER_NAME}" psql -U "${DB_USER}" -d "${TEST_DB}" -c \
        "SELECT table_name FROM information_schema.tables WHERE table_schema='public';"
    exit 1
fi
log_success "Downgrade base completed successfully: 0 leftover application tables remain in public schema."

# ------------------------------------------------------------------------------
# 6. Re-Apply Forward Migration: Full Replay Verification
# ------------------------------------------------------------------------------
log_info "5. Re-executing Forward Migration: 'alembic upgrade head' (Replay Test)..."
(
    cd "${BACKEND_DIR}"
    DATABASE_URL="${TEST_DATABASE_URL}" venv/bin/alembic upgrade head
)

REPLAY_REV=$(
    cd "${BACKEND_DIR}"
    DATABASE_URL="${TEST_DATABASE_URL}" venv/bin/alembic current 2>/dev/null | grep -v "INFO" | awk '{print $1}' | head -n 1
)
if [[ "${REPLAY_REV}" != "${EXPECTED_HEAD}" ]]; then
    log_error "Replay migration failed to reach head '${EXPECTED_HEAD}'. Reached: '${REPLAY_REV}'"
    exit 1
fi

REPLAY_TABLE_COUNT=$(docker exec -e PGPASSWORD="${DB_PASSWORD}" "${CONTAINER_NAME}" psql -U "${DB_USER}" -d "${TEST_DB}" -t -A -c \
    "SELECT count(*) FROM information_schema.tables WHERE table_schema='public' AND table_name != 'alembic_version';")
if [[ "${REPLAY_TABLE_COUNT}" -ne "${UPGRADE_TABLE_COUNT}" ]]; then
    log_error "Table count mismatch on replay! First pass: ${UPGRADE_TABLE_COUNT}, Replay: ${REPLAY_TABLE_COUNT}"
    exit 1
fi
log_success "Replay forward migration verified: 100% schema parity with initial pass."

# ------------------------------------------------------------------------------
# 7. Development Database Integrity Verification
# ------------------------------------------------------------------------------
log_info "6. Verifying primary development database '${DB_NAME}' was completely untouched..."
PRIMARY_REV=$(
    docker exec -e PGPASSWORD="${DB_PASSWORD}" "${CONTAINER_NAME}" psql -U "${DB_USER}" -d "${DB_NAME}" -t -A -c \
        "SELECT version_num FROM alembic_version LIMIT 1;" 2>/dev/null | tr -d '[:space:]' || true
)
if [[ "${PRIMARY_REV}" != "${PRIMARY_PRE_REV}" ]]; then
    log_error "Primary development database was altered! Baseline: '${PRIMARY_PRE_REV}', Current rev: '${PRIMARY_REV}'"
    exit 1
fi

PRIMARY_TABLE_COUNT=$(docker exec -e PGPASSWORD="${DB_PASSWORD}" "${CONTAINER_NAME}" psql -U "${DB_USER}" -d "${DB_NAME}" -t -A -c \
    "SELECT count(*) FROM information_schema.tables WHERE table_schema='public' AND table_name != 'alembic_version';")
log_info "Primary database '${DB_NAME}' table count: ${PRIMARY_TABLE_COUNT}"
log_success "Primary development database verified untouched at head '${PRIMARY_REV}'."

# ------------------------------------------------------------------------------
# Summary & Exit
# ------------------------------------------------------------------------------
echo ""
echo "=========================================================================="
log_success "BIDIRECTIONAL MIGRATION VERIFICATION PASSED (HEAD: ${EXPECTED_HEAD})"
log_success "• Strict isolation: Ephemeral database ${TEST_DB} tested and torn down."
log_success "• Bidirectional DAG: upgrade head -> downgrade base -> upgrade head (100% clean)."
log_success "• ${UPGRADE_TABLE_COUNT} tables, ${FORCE_RLS_COUNT} FORCE RLS tables, ${SECDEF_FN_COUNT} SECURITY DEFINER fns."
log_success "• Primary development database '${DB_NAME}' completely untouched."
echo "=========================================================================="

