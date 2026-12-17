# EduIntel AI — Engineering Standards & Development Workflow

This document outlines the software engineering standards, Git branching rules, code style guidelines, and pull request conventions governing the EduIntel project on branch `develop/production-readiness`.

---

## 1. Git Branching & Release Strategy

EduIntel uses a modified GitFlow branching model tailored for rapid iterative delivery with strict safety boundaries.

```mermaid
gitGraph
    commit id: "v0.1.0-Initial"
    branch develop/production-readiness
    checkout develop/production-readiness
    commit id: "Phase-0-Audit"
    commit id: "Phase-0A-SQLi-Containment"
    branch docs/phase-1-architecture
    checkout docs/phase-1-architecture
    commit id: "docs: add system overview"
    commit id: "docs: add route inventory"
    checkout develop/production-readiness
    merge docs/phase-1-architecture id: "Merge Phase 1 Docs"
    commit id: "Phase-2-Multi-Tenancy"
    checkout main
    merge develop/production-readiness id: "v1.0.0-Production-Release" tag: "v1.0.0"
```

### Branch Hierarchy
- **`main`**: Production branch. Must always be stable, tested, and deployable. Direct commits are forbidden.
- **`develop/production-readiness`**: Integration branch for the 9-phase production-readiness roadmap (Phases 0 through 8). All phase PRs merge here.
- **Feature Branches**:
  - Format: `feature/<phase-number>-<short-description>` (e.g., `feature/phase-2-multi-tenant-rls`).
  - Bugfix format: `fix/<issue-name>` (e.g., `fix/jwt-expiration-timezone`).
  - Documentation format: `docs/<topic>` (e.g., `docs/phase-1-architecture`).

---

## 2. Commit Message Conventions

EduIntel enforces the **Conventional Commits** specification:

```
<type>(<scope>): <short description in present tense>

[optional body explaining WHY and WHAT changed]

[optional footer referencing issues or breaking changes]
```

### Allowed Types:
- **`feat`**: A new user-facing feature or API endpoint.
- **`fix`**: A bug fix or security patch.
- **`docs`**: Documentation changes only (e.g., in `docs/` or `README.md`).
- **`refactor`**: Code restructuring without altering external functionality.
- **`test`**: Adding or updating unit/integration tests.
- **`chore`**: Dependency updates, configuration tweaks, or tooling maintenance.

### Examples:
```text
feat(admin): add parameterized query tool for teacher timetable coverage
fix(auth): correct token expiry calculation to use timezone-aware UTC
docs(api): document all 57 endpoints in route inventory
test(rag): add pytest suite for recursive chunking overlap
```

---

## 3. Code Quality & Styling Standards

### 3.1. Python (Backend)
- **Version**: Python 3.12+
- **Style Guide**: PEP 8 compliance enforced via `ruff`.
- **Typing**: Strict type annotations on all function signatures, parameters, and return values:
  ```python
  async def get_fee_summary(
      student_id: UUID, 
      db: AsyncSession
  ) -> FeeSummaryResponse:
      ...
  ```
- **Pydantic**: Use Pydantic v2 schemas for all request validation and response serialization.
- **Error Handling**: Use explicit FastAPI `HTTPException` with informative error messages and accurate status codes. Never use generic bare `except: pass`.

### 3.2. JavaScript / React (Frontend)
- **Framework**: React 19 with functional components, hooks (`useState`, `useEffect`, `useContext`), and route-level `React.lazy()` + `<Suspense fallback={<PageLoader />}>` code-splitting ([`App.jsx`](file:///home/dell/projects/eduIntel/frontend/src/App.jsx), [`vite.config.js`](file:///home/dell/projects/eduIntel/frontend/vite.config.js)).
- **Styling**: Adhere to the established CSS variable system in `frontend/src/components/ui/ui.css` (primary colors, card backgrounds, typography, border radii). Do not introduce arbitrary inline styling hacks.
- **Icons**: Use `lucide-react` icons exclusively for visual consistency.
- **API Requests**: Centralize HTTP calls through the configured Axios client in `frontend/src/api/client.js` with automated JWT header injection.

---

## 4. Definition of Done (DoD) for Pull Requests

Before any pull request is merged into `develop/production-readiness`:

1. **Automated CI Checks Passing**: All 5 quality and release gates in [`.github/workflows/ci.yml`](file:///home/dell/projects/eduIntel/.github/workflows/ci.yml) pass cleanly:
   - **`lint`**: Backend `ruff check . ../scripts/dr_helper.py ../scripts/prod_smoke_test.py` (Python 3.12, 0 errors) and frontend `npm run lint` (Node 20 / ESLint 9, 0 errors).
   - **`security`**: Gitleaks secret scan across git history, Bandit SAST (`bandit -r app/ -ll -ii` with zero Medium/High findings), `pip-audit`, and `npm audit`.
   - **`backend`**: PostgreSQL 16 + Redis 7.2 services, unprivileged `eduintel_app` & daemon role provisioning, `alembic upgrade head` (35 revisions), offline RAG benchmark, loopback-filtered network guard, `1,306/1,306` pytest suite passing (`79.58%` coverage), and coverage ratchet enforcement (`--cov-fail-under=66`).
   - **`frontend`**: All 26 Vitest portal, error-boundary, and lazy-routing tests passing (9 suites), Node.js SEC-11 demo mode security audit (8 tests), and `npm run build` code-split production compilation succeeding with zero chunk warnings.
   - **`release_gates`**: Production Docker builds (`eduintel-backend:ci` / `eduintel-frontend:ci`), non-root UID `10001` & zero-`gcc` checks, live container Google RE2 DFA verification, `Caddyfile.prod` validation, Trivy (`--severity CRITICAL --exit-code 1`), DR script syntax, `docker-compose.prod.yml`, `amtool`/`promtool`, and Terraform schema validation.
2. **Zero Application Regression**: All 1,306 backend and 26 frontend unit/integration tests pass cleanly with zero state residue across tests.
3. **Zero Hardcoded Secrets**: Scanned to confirm no passwords, JWT secret keys, Gemini API tokens, or cloud credentials exist in commit diffs.
4. **Database Migration Safety**: If models were updated, a valid Alembic migration is included with tested `upgrade()` and `downgrade()` methods.
5. **Documentation Updated**: Relevant markdown documents under `docs/` (e.g. `route-inventory.md`, `feature-matrix.md`, `testing-strategy.md`, `authorization-matrix.md`) are updated to reflect the new state.
6. **Architectural Review**: Confirms that module boundary integrity is preserved (no cyclic dependencies, no unauthorized cross-module database writes, no bypass of tenant context).

