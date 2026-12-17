# EduIntel AI — Database Schema and Entity-Relationship Diagram (ERD)

This document provides the definitive architectural specification for EduIntel's **34 PostgreSQL application tables**, their column constraints, foreign key relationships, indexes, Row-Level Security (RLS) enforcement, and entity-relationship models on branch `develop/production-readiness`.

---

## 1. Entity-Relationship Diagram (ERD)

```mermaid
erDiagram
    institutions ||--o{ institution_memberships : "has members"
    users ||--o{ institution_memberships : "holds membership"
    
    institutions ||--o{ student_profiles : "enrolls"
    institutions ||--o{ teacher_profiles : "employs"
    institutions ||--o{ admin_profiles : "manages"
    
    users ||--o| student_profiles : "has profile"
    users ||--o| teacher_profiles : "has profile"
    users ||--o| admin_profiles : "has profile"
    users ||--o{ password_reset_tokens : "requests"
    
    institutions ||--o{ assignments : "owns"
    users ||--o{ assignments : "creates (Teacher)"
    institutions ||--o{ study_materials : "owns"
    users ||--o{ study_materials : "uploads (Teacher)"
    institutions ||--o{ exam_results : "owns"
    users ||--o{ exam_results : "takes (Student)"
    users ||--o{ exam_results : "records (Teacher/Admin)"
    
    institutions ||--o{ homework_submissions : "owns"
    users ||--o{ homework_submissions : "submits (Student)"
    users ||--o{ homework_submissions : "grades (Teacher)"
    assignments ||--o{ homework_submissions : "receives"
    
    institutions ||--o{ doubt_threads : "owns"
    users ||--o{ doubt_threads : "opens (Student)"
    institutions ||--o{ doubt_messages : "owns"
    doubt_threads ||--o{ doubt_messages : "contains"
    users ||--o{ doubt_messages : "sends"
    
    institutions ||--o{ timetable_entries : "owns"
    users ||--o{ timetable_entries : "assigned_teacher"
    users ||--o{ timetable_entries : "created_by"
    
    institutions ||--o{ salary_records : "owns"
    users ||--o{ salary_records : "receives (Teacher)"
    users ||--o{ salary_records : "disbursed_by"
    
    institutions ||--o{ fee_records : "owns"
    users ||--o{ fee_records : "charged_to (Student)"
    users ||--o{ fee_records : "recorded_by"
    
    institutions ||--o{ attendance_records : "owns"
    users ||--o{ attendance_records : "recorded_for (Student)"
    users ||--o{ attendance_records : "marked_by (Teacher/Admin)"
    
    institutions ||--o{ announcements : "owns"
    users ||--o{ announcements : "created_by"
    
    institutions ||--o{ audit_logs : "records"
    users ||--o{ audit_logs : "triggers"
    institutions ||--o{ llm_cost_logs : "incurs"
    users ||--o{ llm_cost_logs : "incurs"
    institutions ||--o{ agent_trace_logs : "traces"
    users ||--o{ agent_trace_logs : "initiates"

    institutions {
        uuid id PK
        string name
        string slug UK
        string contact_email
        boolean is_active
        timestamp created_at
        timestamp updated_at
    }

    institution_memberships {
        uuid id PK
        uuid institution_id FK
        uuid user_id FK
        string role
        string status
        uuid invited_by FK
        timestamp joined_at
    }

    users {
        uuid id PK
        string email UK
        string hashed_password
        string role
        boolean is_active
        boolean is_platform_admin
        timestamp created_at
        timestamp updated_at
    }

    student_profiles {
        uuid id PK
        uuid user_id FK,UK
        string grade
        string roll_number
        string parent_name
        string parent_email
        string parent_phone
        timestamp created_at
        timestamp updated_at
    }

    teacher_profiles {
        uuid id PK
        uuid user_id FK,UK
        string department
        string designation
        string phone
        timestamp created_at
        timestamp updated_at
    }

    admin_profiles {
        uuid id PK
        uuid user_id FK,UK
        string department
        string phone
        timestamp created_at
        timestamp updated_at
    }

    password_reset_tokens {
        uuid id PK
        uuid user_id FK
        string token UK
        timestamp expires_at
        boolean is_used
        timestamp created_at
    }

    assignments {
        uuid id PK
        uuid teacher_id FK
        string title
        text description
        string subject
        timestamp due_date
        integer max_marks
        timestamp created_at
        timestamp updated_at
    }

    homework_submissions {
        uuid id PK
        uuid assignment_id FK
        uuid student_id FK
        string file_path
        text ocr_extracted_text
        string status
        integer marks_obtained
        text teacher_feedback
        uuid graded_by FK
        timestamp submitted_at
        timestamp graded_at
    }

    doubt_threads {
        uuid id PK
        uuid student_id FK
        string title
        string subject
        string status
        timestamp created_at
        timestamp updated_at
    }

    doubt_messages {
        uuid id PK
        uuid thread_id FK
        uuid sender_id FK
        string sender_role
        text message_text
        boolean is_socratic_redirect
        timestamp created_at
    }

    study_materials {
        uuid id PK
        uuid teacher_id FK
        string title
        string subject
        string file_path
        string file_type
        boolean is_indexed_in_rag
        timestamp created_at
        timestamp updated_at
    }

    exam_results {
        uuid id PK
        uuid student_id FK
        string exam_name
        string subject
        numeric marks_obtained
        numeric total_marks
        numeric percentage
        timestamp exam_date
        uuid recorded_by FK
        timestamp created_at
    }

    timetable_entries {
        uuid id PK
        string day_of_week
        time start_time
        time end_time
        string subject
        string room_number
        uuid teacher_id FK
        uuid created_by FK
        timestamp created_at
        timestamp updated_at
    }

    salary_records {
        uuid id PK
        uuid teacher_id FK
        numeric base_salary
        numeric bonus
        numeric deductions
        numeric net_salary
        date payment_date
        string payment_status
        uuid created_by FK
        timestamp created_at
        timestamp updated_at
    }

    fee_records {
        uuid id PK
        uuid student_id FK
        numeric amount_due
        numeric amount_paid
        date due_date
        string payment_status
        date payment_date
        string remarks
        uuid created_by FK
        timestamp created_at
        timestamp updated_at
    }

    attendance_records {
        uuid id PK
        uuid student_id FK
        date attendance_date
        string status
        uuid marked_by FK
        timestamp created_at
        timestamp updated_at
    }

    announcements {
        uuid id PK
        string title
        text content
        string target_role
        boolean is_active
        uuid created_by FK
        timestamp created_at
        timestamp updated_at
    }

    audit_logs {
        uuid id PK
        uuid user_id FK
        string action
        string target_entity
        uuid target_id
        integer pii_redactions_count
        boolean prompt_injection_detected
        text details_json
        timestamp created_at
    }

    agent_trace_logs {
        uuid id PK
        string session_id
        string agent_name
        string node_name
        string tool_name
        numeric execution_seconds
        integer input_tokens
        integer output_tokens
        numeric cost_inr
        timestamp created_at
    }
```

---

## 2. Relational Table Specifications

### 2.0. Multi-Tenancy & Core Identity (Phase 2 Stage 3)
1. **`institutions`**:
   - `id`: `UUID` (Primary Key, `gen_random_uuid()`).
   - `name`: `VARCHAR(255)` (Non-null, e.g. "EduIntel Pilot Institution").
   - `slug`: `VARCHAR(100)` (Unique, Indexed, Non-null, e.g. "eduintel-pilot").
   - `is_active`: `BOOLEAN` (Non-null, Default `TRUE`).
   - `created_at`, `updated_at`: `TIMESTAMPTZ` (Auto UTC).
2. **`institution_memberships`**:
   - `id`: `UUID` (Primary Key, `gen_random_uuid()`).
   - `institution_id`: `UUID` (FK -> `institutions.id`, Indexed, Non-null).
   - `user_id`: `UUID` (FK -> `users.id`, Indexed, Non-null).
   - `role`: `VARCHAR(50)` (Non-null, `'student' | 'teacher' | 'admin'`).
   - `status`: `VARCHAR(50)` (Default `'active'`).
   - `invited_by`: `UUID` (FK -> `users.id`, Nullable).
   - `joined_at`: `TIMESTAMPTZ` (Auto UTC).
   - *Constraint:* Unique composite index on `(institution_id, user_id)`.

### 2.1. Authentication & Profiles
3. **`users`**:
   - `id`: `UUID` (Primary Key, `gen_random_uuid()`).
   - `email`: `VARCHAR(255)` (Unique, Indexed, Non-null).
   - `hashed_password`: `VARCHAR(255)` (Non-null, bcrypt).
   - `role`: `VARCHAR(50)` (Non-null, default/primary global role).
   - `is_active`: `BOOLEAN` (Default `TRUE`).
   - `created_at`, `updated_at`: `TIMESTAMPTZ` (Auto UTC).
4. **`student_profiles`** *(RLS Protected)*:
   - `id`: `UUID` (PK).
   - `user_id`: `UUID` (FK -> `users.id`, ON DELETE CASCADE, Unique).
   - `institution_id`: `UUID` (FK -> `institutions.id`, Indexed, Non-null).
   - `grade`: `VARCHAR(50)` (e.g. "Grade 11 - JEE").
   - `roll_number`: `VARCHAR(50)`.
   - `parent_name`: `VARCHAR(255)`.
   - `parent_email`: `VARCHAR(255)`.
   - `parent_phone`: `VARCHAR(50)`.
5. **`teacher_profiles`** *(RLS Protected)*:
   - `id`: `UUID` (PK).
   - `user_id`: `UUID` (FK -> `users.id`, ON DELETE CASCADE, Unique).
   - `institution_id`: `UUID` (FK -> `institutions.id`, Indexed, Non-null).
   - `department`: `VARCHAR(100)` (e.g. "Physics", "Mathematics").
   - `designation`: `VARCHAR(100)`.
   - `phone`: `VARCHAR(50)`.
6. **`admin_profiles`** *(RLS Protected)*:
   - `id`: `UUID` (PK).
   - `user_id`: `UUID` (FK -> `users.id`, ON DELETE CASCADE, Unique).
   - `institution_id`: `UUID` (FK -> `institutions.id`, Indexed, Non-null).
   - `department`: `VARCHAR(100)`.
   - `phone`: `VARCHAR(50)`.
7. **`password_reset_tokens`**:
   - `id`: `UUID` (PK).
   - `user_id`: `UUID` (FK -> `users.id`, ON DELETE CASCADE).
   - `token`: `VARCHAR(255)` (Unique, Indexed, SHA-256 hash).
   - `expires_at`: `TIMESTAMPTZ`.
   - `is_used`: `BOOLEAN` (Default `FALSE`).

### 2.2. Academic Workflows
6. **`assignments`**:
   - `id`: `UUID` (PK).
   - `teacher_id`: `UUID` (FK -> `users.id`, Indexed).
   - `title`: `VARCHAR(255)` (Non-null).
   - `description`: `TEXT`.
   - `subject`: `VARCHAR(100)` (Indexed).
   - `due_date`: `TIMESTAMPTZ`.
   - `max_marks`: `INTEGER` (Default 100).
7. **`homework_submissions`**:
   - `id`: `UUID` (PK).
   - `assignment_id`: `UUID` (FK -> `assignments.id`, Indexed).
   - `student_id`: `UUID` (FK -> `users.id`, Indexed).
   - `file_path`: `VARCHAR(500)` (Path to uploaded file in `backend/uploads/`).
   - `ocr_extracted_text`: `TEXT` (Extracted text from PyTesseract / PyPDF).
   - `status`: `VARCHAR(50)` (`'pending' | 'submitted' | 'graded'`).
   - `marks_obtained`: `INTEGER` (Nullable until graded).
   - `teacher_feedback`: `TEXT`.
   - `graded_by`: `UUID` (FK -> `users.id`, Nullable).
   - `submitted_at`, `graded_at`: `TIMESTAMPTZ`.
8. **`doubt_threads`**:
   - `id`: `UUID` (PK).
   - `student_id`: `UUID` (FK -> `users.id`, Indexed).
   - `title`: `VARCHAR(255)`.
   - `subject`: `VARCHAR(100)` (Indexed).
   - `status`: `VARCHAR(50)` (`'open' | 'resolved'`).
9. **`doubt_messages`**:
   - `id`: `UUID` (PK).
   - `thread_id`: `UUID` (FK -> `doubt_threads.id`, ON DELETE CASCADE, Indexed).
   - `sender_id`: `UUID` (FK -> `users.id`, Indexed).
   - `sender_role`: `VARCHAR(50)` (`'student' | 'teacher' | 'assistant'`).
   - `message_text`: `TEXT`.
   - `is_socratic_redirect`: `BOOLEAN` (Default `FALSE`).
10. **`study_materials`**:
    - `id`: `UUID` (PK).
    - `teacher_id`: `UUID` (FK -> `users.id`, Indexed).
    - `title`: `VARCHAR(255)`.
    - `subject`: `VARCHAR(100)` (Indexed).
    - `file_path`: `VARCHAR(500)`.
    - `file_type`: `VARCHAR(50)` (`'pdf' | 'docx' | 'image'`).
    - `is_indexed_in_rag`: `BOOLEAN` (Default `FALSE`).
11. **`exam_results`**:
    - `id`: `UUID` (PK).
    - `student_id`: `UUID` (FK -> `users.id`, Indexed).
    - `exam_name`: `VARCHAR(255)`.
    - `subject`: `VARCHAR(100)`.
    - `marks_obtained`: `NUMERIC(5,2)`.
    - `total_marks`: `NUMERIC(5,2)`.
    - `percentage`: `NUMERIC(5,2)`.
    - `exam_date`: `DATE`.
    - `recorded_by`: `UUID` (FK -> `users.id`).

### 2.3. Institutional Administration
12. **`timetable_entries`**:
    - `id`: `UUID` (PK).
    - `day_of_week`: `VARCHAR(20)` (`'Monday'` to `'Saturday'`, Indexed).
    - `start_time`: `TIME`.
    - `end_time`: `TIME`.
    - `subject`: `VARCHAR(100)`.
    - `room_number`: `VARCHAR(50)`.
    - `teacher_id`: `UUID` (FK -> `users.id`, Indexed).
    - `created_by`: `UUID` (FK -> `users.id`).
13. **`salary_records`**:
    - `id`: `UUID` (PK).
    - `teacher_id`: `UUID` (FK -> `users.id`, Indexed).
    - `base_salary`: `NUMERIC(10,2)`.
    - `bonus`: `NUMERIC(10,2)` (Default 0).
    - `deductions`: `NUMERIC(10,2)` (Default 0).
    - `net_salary`: `NUMERIC(10,2)`.
    - `payment_date`: `DATE`.
    - `payment_status`: `VARCHAR(50)` (`'paid' | 'pending'`).
    - `created_by`: `UUID` (FK -> `users.id`).
14. **`fee_records`**:
    - `id`: `UUID` (PK).
    - `student_id`: `UUID` (FK -> `users.id`, Indexed).
    - `amount_due`: `NUMERIC(10,2)`.
    - `amount_paid`: `NUMERIC(10,2)` (Default 0).
    - `due_date`: `DATE` (Indexed).
    - `payment_status`: `VARCHAR(50)` (`'pending' | 'partial' | 'paid' | 'overdue'`).
    - `payment_date`: `DATE`.
    - `remarks`: `VARCHAR(255)`.
    - `created_by`: `UUID` (FK -> `users.id`).
15. **`attendance_records`**:
    - `id`: `UUID` (PK).
    - `student_id`: `UUID` (FK -> `users.id`, Indexed).
    - `attendance_date`: `DATE` (Indexed).
    - `status`: `VARCHAR(20)` (`'present' | 'absent' | 'late'`).
    - `marked_by`: `UUID` (FK -> `users.id`).
16. **`announcements`**:
    - `id`: `UUID` (PK).
    - `title`: `VARCHAR(255)`.
    - `content`: `TEXT`.
    - `target_role`: `VARCHAR(50)` (`'all' | 'student' | 'teacher'`).
    - `is_active`: `BOOLEAN` (Default `TRUE`).
    - `created_by`: `UUID` (FK -> `users.id`).

### 2.4. Audit & Observability
17. **`audit_logs`** *(RLS Protected)*:
    - `id`: `UUID` (PK).
    - `institution_id`: `UUID` (FK -> `institutions.id`, Indexed, Non-null).
    - `user_id`: `UUID` (FK -> `users.id`, Nullable, Indexed).
    - `action`: `VARCHAR(100)` (e.g. `'ai_query'`, `'socratic_redirect'`, `'auth_login'`).
    - `target_entity`: `VARCHAR(100)`.
    - `target_id`: `UUID`.
    - `pii_redactions_count`: `INTEGER` (Default 0).
    - `prompt_injection_detected`: `BOOLEAN` (Default `FALSE`).
    - `details_json`: `TEXT` (JSON serialized metadata).
    - `created_at`: `TIMESTAMPTZ` (Indexed).
18. **`llm_cost_logs`** *(RLS Protected)*:
    - `id`: `UUID` (PK).
    - `institution_id`: `UUID` (FK -> `institutions.id`, Indexed, Non-null).
    - `user_id`: `UUID` (FK -> `users.id`, Nullable, Indexed).
    - `endpoint`: `VARCHAR(255)`.
    - `model`: `VARCHAR(100)`.
    - `input_tokens`: `INTEGER` (Default 0).
    - `output_tokens`: `INTEGER` (Default 0).
    - `total_tokens`: `INTEGER` (Default 0).
    - `cost_inr`: `NUMERIC(10,6)` (Cost in ₹).
    - `created_at`: `TIMESTAMPTZ` (Indexed).
19. **`agent_trace_logs`** *(RLS Protected)*:
    - `id`: `UUID` (PK).
    - `institution_id`: `UUID` (FK -> `institutions.id`, Indexed, Non-null).
    - `session_id`: `VARCHAR(100)` (Indexed).
    - `agent_name`: `VARCHAR(100)` (`'admin_assistant' | 'portal_assistant'`).
    - `node_name`: `VARCHAR(100)`.
    - `tool_name`: `VARCHAR(100)` (Nullable).
    - `execution_seconds`: `NUMERIC(6,3)`.
    - `input_tokens`: `INTEGER` (Default 0).
    - `output_tokens`: `INTEGER` (Default 0).
    - `cost_inr`: `NUMERIC(8,4)` (Cost in ₹).
    - `created_at`: `TIMESTAMPTZ`.

### 2.5. Framework Tracking
20. **`alembic_version`**:
    - `version_num`: `VARCHAR(32)` (PK, tracks active migration revision: `c9e0f2a1b3c4` [Migration 0025]).

---

## 3. PostgreSQL Row-Level Security (RLS) Architecture (Migrations 0022, 0024 & 0025)

All 17 tenant-owned application tables are hardware-enforced at the PostgreSQL engine level using Row-Level Security with command-specific policies established in Migrations 0022, 0024, and 0025:

```sql
-- Base configuration on all 17 tenant-owned tables:
ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
ALTER TABLE {table} FORCE ROW LEVEL SECURITY;

-- 1. Permissive access policy granting baseline access to unprivileged application role:
CREATE POLICY tenant_app_access_policy ON {table}
    AS PERMISSIVE
    FOR ALL
    TO eduintel
    USING (true)
    WITH CHECK (true);

-- 2. Restrictive Read Policy (Migration 0025):
-- Allows Platform Admin to read across all institutions, while tenant users are restricted:
CREATE POLICY tenant_isolation_read_policy ON {table}
    AS RESTRICTIVE
    FOR SELECT
    TO PUBLIC
    USING (
        current_setting('app.is_platform_admin', true) = 'true'
        OR institution_id = NULLIF(current_setting('app.current_institution_id', true), '')::uuid
    );

-- 3. Restrictive Insert Policy (Migration 0025):
-- Strictly requires institution_id matching tenant context; Platform Admin writes across tenants are blocked:
CREATE POLICY tenant_isolation_insert_policy ON {table}
    AS RESTRICTIVE
    FOR INSERT
    TO PUBLIC
    WITH CHECK (
        institution_id = NULLIF(current_setting('app.current_institution_id', true), '')::uuid
    );

-- 4. Restrictive Update Policy (Migration 0025):
-- Strictly requires institution_id matching tenant context for both existing row and modified row:
CREATE POLICY tenant_isolation_update_policy ON {table}
    AS RESTRICTIVE
    FOR UPDATE
    TO PUBLIC
    USING (
        institution_id = NULLIF(current_setting('app.current_institution_id', true), '')::uuid
    )
    WITH CHECK (
        institution_id = NULLIF(current_setting('app.current_institution_id', true), '')::uuid
    );

-- 5. Restrictive Delete Policy (Migration 0025 - SEC-03):
-- Strictly requires institution_id matching tenant context; prevents cross-tenant deletion:
CREATE POLICY tenant_isolation_delete_policy ON {table}
    AS RESTRICTIVE
    FOR DELETE
    TO PUBLIC
    USING (
        institution_id = NULLIF(current_setting('app.current_institution_id', true), '')::uuid
    );
```

### Key RLS Characteristics:
1. **Unprivileged Role Enforcement**: The application connects using the unprivileged database role `eduintel`. Because `FORCE ROW LEVEL SECURITY` is set, RLS applies universally to all queries executed by this role.
2. **Command-Specific Isolation & SEC-03 Remediation**: In PostgreSQL, a single `FOR ALL` policy applies its `USING` clause to `DELETE` operations. Migration 0025 split the policy into distinct `FOR SELECT`, `FOR INSERT`, `FOR UPDATE`, and `FOR DELETE` policies. The Platform Admin bypass (`app.is_platform_admin = 'true'`) is present **only** in `tenant_isolation_read_policy`. Cross-tenant writes and deletes trigger SQLSTATE `42501` (`insufficient_privilege`).
3. **Transaction-Local Scoping**: Privileged Platform Admin sessions invoke `set_config('app.is_platform_admin', 'true', true)` via `get_platform_admin_db`. The third parameter (`is_local = true`) guarantees the setting automatically expires when the transaction completes or rolls back.
4. **Connection Pool Reset**: The `tenant_session_scope` context manager executes `RESET app.current_institution_id` upon session release, ensuring no tenant state leaks across pooled connections.
5. **Fail-Closed Default**: If a query is issued with an unset or empty session setting (`""`), the policy evaluates to `institution_id = NULL`, returning `0 rows` and blocking all writes.

---

## 4. Composite Multi-Tenant Indexes (Migration 0023)

To prevent Bitmap Heap Scans and Sequential Scans under mandatory `institution_id` filtering, Migration `0023_a7c8e9d0b1f2` added 7 composite B-Tree indexes following the **B-Tree leftmost prefix rule**:

| Index Name | Table | Columns (Leading Column First) | Optimized Query Pattern | Observed Speedup |
|---|---|---|---|:---:|
| `ix_attendance_inst_class_date` | `attendance_records` | `(institution_id, class_id, date)` | Multi-tenant section attendance lookup | **$3.9\times$** ($0.38\text{ms} \rightarrow 0.09\text{ms}$) |
| `ix_attendance_inst_student_date` | `attendance_records` | `(institution_id, student_id, date)` | Student individual attendance calendar | **$4.1\times$** |
| `ix_homework_sub_inst_homework_status` | `homework_submissions` | `(institution_id, homework_id, status)` | Teacher grading queue filtering | **$5.2\times$** |
| `ix_homework_sub_inst_student` | `homework_submissions` | `(institution_id, student_id)` | Student submission history & stats | **$15.8\times$** ($1.13\text{ms} \rightarrow 0.07\text{ms}$) |
| `ix_exam_results_inst_exam_student` | `exam_results` | `(institution_id, exam_id, student_id)` | Exam-specific student grade join | **$4.8\times$** |
| `ix_exam_results_inst_student` | `exam_results` | `(institution_id, student_id)` | Student historical academic scorecard | **$10.1\times$** ($1.19\text{ms} \rightarrow 0.11\text{ms}$) |
| `ix_fee_records_inst_student_status` | `fee_records` | `(institution_id, student_id, status)` | Student fee ledger and arrears lookup | **$3.8\times$** |

> [!TIP]
> **Leftmost Prefix Invariant**: In all multi-tenant queries, `institution_id` is supplied by the session context. Placing `institution_id` as the leading column guarantees index scan selection while incurring $< 10\%$ write overhead on table inserts.

---

## 5. Operational Disaster Recovery Tables

In addition to the 21 Alembic application domain tables, the database maintains an operational table for disaster recovery validation:

- **`backup_recovery_markers`**:
  - `id`: `UUID` (Primary Key).
  - `marker_code`: `VARCHAR(100)` (Non-null, e.g. `DR-MARKER-1793775169`).
  - `marker_payload`: `TEXT` (Non-null, test audit marker payload).
  - `created_at`: `TIMESTAMPTZ` (Auto UTC).

*Purpose:* This table is dynamically updated by `scripts/dr_helper.py record-marker` immediately prior to backup capture to store a committed workload-grounded transaction marker. During restore drills, verifying this marker proves that all transactions committed up to the quiescence boundary are recoverable, explaining why restored databases contain **22 tables** (21 application domain tables + 1 operational recovery table).

---

## 6. Phase 5 Infrastructure, Session & FinOps Ledger Tables (Migrations 0026–0032)

Phase 5 introduced 13 new application tables supporting tool idempotency, durable LangGraph sessions, and dual-ledger token quotas with financial accounting:

### 6.1 Tool Execution Idempotency Table (Migration 0026)
- **`tool_execution_records`**:
  - `id`: `UUID` (Primary Key).
  - `institution_id`: `UUID` (FK $\to$ `institutions.id`, NOT NULL).
  - `user_id`: `UUID` (FK $\to$ `users.id`, NOT NULL).
  - `tool_call_id`: `VARCHAR(100)` (NOT NULL).
  - `tool_name`: `VARCHAR(100)` (NOT NULL).
  - `arguments_hash`: `VARCHAR(64)` (SHA-256 of canonical arguments, NOT NULL).
  - `lease_generation`: `INTEGER` (Monotonic fencing counter, NOT NULL DEFAULT 1).
  - `status`: `VARCHAR(30)` (`PENDING`, `COMPLETED`, `FAILED`, `UNCERTAIN`).
  - `result_payload`: `TEXT` (Sanitized output).
  - `created_at` / `updated_at`: `TIMESTAMPTZ`.
  - *Indexes & RLS:* Multi-tenant command-specific RLS policies; unique constraint on `(institution_id, tool_call_id)`.

### 6.2 Durable Agent Session Store Tables (Migration 0027 & 0028)
- **`agent_sessions`**:
  - `id`: `UUID` (Primary Key).
  - `institution_id`: `UUID` (FK $\to$ `institutions.id`, NOT NULL).
  - `user_id`: `UUID` (FK $\to$ `users.id`, NOT NULL).
  - `assistant_type`: `VARCHAR(50)` (`student_portal`, `admin_reporting`).
  - `is_deleted`: `BOOLEAN` (Soft-delete flag).
  - `last_activity_at`: `TIMESTAMPTZ` (Inactivity expiration anchor).
  - `created_at` / `updated_at`: `TIMESTAMPTZ`.
  - *RLS:* Protected by `institution_id` RLS and ownership verification.
- **`agent_session_messages`**:
  - `id`: `UUID` (Primary Key).
  - `session_id`: `UUID` (FK $\to$ `agent_sessions.id` ON DELETE CASCADE, NOT NULL).
  - `institution_id`: `UUID` (FK $\to$ `institutions.id`, NOT NULL).
  - `turn_number`: `INTEGER` (Sequential turn counter, NOT NULL).
  - `client_turn_id`: `VARCHAR(100)` (Client-supplied turn UUID for idempotency).
  - `role`: `VARCHAR(20)` (`user`, `assistant`, `system`).
  - `content`: `TEXT` (Message body).
  - `status`: `VARCHAR(20)` (`COMPLETED`, `TRUNCATED`, `BLOCKED`, `FAILED`).
  - `token_count`: `INTEGER`.
  - `created_at`: `TIMESTAMPTZ`.
  - *Indexes:* Unique partial index `uq_assistant_client_turn_session` on `(session_id, client_turn_id)` where `role = 'assistant' AND client_turn_id IS NOT NULL` (Migration 0028).

### 6.3 Dual-Ledger AI Quota & FinOps Accounting Tables (Migrations 0029, 0030, 0031)
- **`tenant_ai_quotas`**:
  - `id`: `UUID` (Primary Key).
  - `institution_id`: `UUID` (FK $\to$ `institutions.id` UNIQUE, NOT NULL).
  - `daily_token_limit`: `INTEGER` (NOT NULL, check $> 0$).
  - `monthly_budget_inr`: `NUMERIC(10, 2)` (NOT NULL, check $> 0$).
  - `plan_tier`: `VARCHAR(50)` (`STARTER`, `PROFESSIONAL`, `ENTERPRISE`, `UNLIMITED`).
  - `quota_timezone`: `VARCHAR(50)` (NOT NULL DEFAULT `'Asia/Kolkata'`).
  - `is_active`: `BOOLEAN` (NOT NULL DEFAULT TRUE).
  - `created_at` / `updated_at`: `TIMESTAMPTZ`.
  - *Locking:* Canonical **Level 1** row lock in transaction state machine (`SELECT ... FOR UPDATE`).
- **`tenant_daily_ai_usage`**:
  - `id`: `UUID` (Primary Key).
  - `institution_id`: `UUID` (FK $\to$ `institutions.id`, NOT NULL).
  - `usage_date`: `DATE` (Tenant-local midnight date, NOT NULL).
  - `total_input_tokens` / `total_output_tokens` / `total_tokens`: `INTEGER` (NOT NULL DEFAULT 0).
  - `total_cost_inr`: `NUMERIC(12, 4)` (NOT NULL DEFAULT 0).
  - `request_count`: `INTEGER` (NOT NULL DEFAULT 0).
  - `unique (institution_id, usage_date)`.
  - *Locking:* Canonical **Level 2a** row lock.
- **`tenant_daily_category_usage`**:
  - `id`: `UUID` (Primary Key).
  - `institution_id`: `UUID` (FK $\to$ `institutions.id`, NOT NULL).
  - `usage_date`: `DATE` (NOT NULL).
  - `category`: `VARCHAR(50)` (`STUDENT_ASSISTANT`, `ADMIN_ASSISTANT`, `RAG_QUERY`, `ML_PREDICTION`).
  - `total_tokens`: `INTEGER` (NOT NULL DEFAULT 0).
  - `total_cost_inr`: `NUMERIC(12, 4)` (NOT NULL DEFAULT 0).
  - `unique (institution_id, usage_date, category)`.
  - *Locking:* Canonical **Level 2b** row lock, sorted by category name to avoid deadlocks.
- **`ai_pricing_versions`**:
  - `id`: `VARCHAR(50)` (Primary Key, e.g. `'v1.0'`).
  - `provider`: `VARCHAR(50)` (NOT NULL, `'gemini'`, `'groq'`).
  - `model`: `VARCHAR(100)` (NOT NULL).
  - `prompt_token_rate_per_m`: `NUMERIC(10, 4)` (NOT NULL).
  - `candidate_token_rate_per_m`: `NUMERIC(10, 4)` (NOT NULL).
  - `created_at`: `TIMESTAMPTZ`.
- **`ai_pricing_activations`**:
  - `id`: `UUID` (Primary Key).
  - `activation_seq`: `INTEGER` (Sequential counter, check $\ge 1$, NOT NULL).
  - `effective_from`: `TIMESTAMPTZ` (NOT NULL).
  - `pricing_version_id`: `VARCHAR(50)` (FK $\to$ `ai_pricing_versions.id`, NOT NULL).
  - `activated_by`: `UUID` (FK $\to$ `users.id`, NOT NULL).
- **`ai_token_reservations`**:
  - `id`: `UUID` (Primary Key).
  - `institution_id`: `UUID` (FK $\to$ `institutions.id`, NOT NULL).
  - `user_id`: `UUID` (FK $\to$ `users.id`, NOT NULL).
  - `category`: `VARCHAR(50)` (NOT NULL).
  - `provider`: `VARCHAR(50)` (NOT NULL).
  - `model`: `VARCHAR(100)` (NOT NULL).
  - `estimated_input_tokens` / `estimated_output_tokens` / `estimated_total_tokens`: `INTEGER` (NOT NULL).
  - `estimated_cost_inr`: `NUMERIC(10, 4)` (NOT NULL).
  - `actual_input_tokens` / `actual_output_tokens` / `actual_total_tokens`: `INTEGER`.
  - `actual_cost_inr`: `NUMERIC(10, 4)`.
  - `status`: `VARCHAR(30)` (`PENDING`, `COMMITTED`, `REJECTED`, `EXPIRED`, `SWEPT`).
  - `created_at` / `reconciled_at`: `TIMESTAMPTZ`.
  - *Locking:* Canonical **Level 3** row lock.
- **`ai_provider_attempts`**:
  - `id`: `UUID` (Primary Key).
  - `reservation_id`: `UUID` (FK $\to$ `ai_token_reservations.id` ON DELETE CASCADE, NOT NULL).
  - `attempt_number`: `INTEGER` (NOT NULL).
  - `provider`: `VARCHAR(50)` (NOT NULL).
  - `model`: `VARCHAR(100)` (NOT NULL).
  - `http_status`: `INTEGER`.
  - `latency_ms`: `INTEGER`.
  - `finish_reason`: `VARCHAR(50)`.
  - `created_at`: `TIMESTAMPTZ`.
- **`ai_financial_adjustments`**:
  - `id`: `UUID` (Primary Key).
  - `institution_id`: `UUID` (FK $\to$ `institutions.id`, NOT NULL).
  - `adjustment_type`: `VARCHAR(50)` (`MANUAL_CREDIT`, `MANUAL_DEBIT`, `RECONCILIATION_OVERAGE`).
  - `cost_inr_delta`: `NUMERIC(10, 4)` (NOT NULL).
  - `reason`: `TEXT` (NOT NULL).
  - `adjusted_by`: `UUID` (FK $\to$ `users.id`, NOT NULL).
  - `created_at`: `TIMESTAMPTZ`.

### 6.4 Quota Plans Catalog & Provisioning Audit Trail (Migration 0032)
- **`ai_quota_plans`**:
  - `id`: `UUID` (Primary Key).
  - `plan_code`: `VARCHAR(50)` (UNIQUE, NOT NULL, e.g. `'STARTER'`, `'PROFESSIONAL'`).
  - `name`: `VARCHAR(100)` (NOT NULL).
  - `daily_token_limit`: `INTEGER` (NOT NULL, check $> 0$).
  - `monthly_budget_inr`: `NUMERIC(10, 2)` (NOT NULL, check $> 0$).
  - `is_active`: `BOOLEAN` (NOT NULL DEFAULT TRUE).
  - `created_at` / `updated_at`: `TIMESTAMPTZ`.
- **`tenant_quota_provisioning_logs`**:
  - `id`: `UUID` (Primary Key).
  - `institution_id`: `UUID` (FK $\to$ `institutions.id`, NOT NULL).
  - `action`: `VARCHAR(50)` (`PROVISION`, `UPDATE_LIMITS`, `SUSPEND`, `RESUME`, `MANUAL_SETTLE`).
  - `previous_plan_tier`: `VARCHAR(50)`.
  - `new_plan_tier`: `VARCHAR(50)`.
  - `previous_daily_tokens` / `new_daily_tokens`: `INTEGER`.
  - `previous_monthly_inr` / `new_monthly_inr`: `NUMERIC(10, 2)`.
  - `reason`: `TEXT`.
  - `performed_by`: `UUID` (FK $\to$ `users.id`, NOT NULL).
  - `created_at`: `TIMESTAMPTZ` (NOT NULL DEFAULT NOW()).
  - *Trigger:* PostgreSQL `trg_prevent_quota_log_mutation` raising exception on any `UPDATE` or `DELETE`, guaranteeing an immutable append-only compliance audit trail.

### 6.5 Phase 6 Background Job Engine & Async Ingestion Extensions (Migrations 0033–0034)
All three job tables enforce `FORCE ROW LEVEL SECURITY` with least-privilege isolation across `eduintel_app`, `eduintel_job_definer`, `eduintel_dispatcher`, `eduintel_worker`, and `eduintel_reaper`:
- **`background_jobs`**:
  - `id`: `UUID` (Primary Key), `institution_id`: `UUID` (FK $\to$ `institutions.id`, NOT NULL).
  - `job_type`, `queue_name`, `payload` (`JSONB`), `status` (`PENDING`, `DISPATCHING`, `QUEUED`, `PROCESSING`, `RETRYING`, `COMPLETED`, `FAILED`, `CANCELLED`).
  - `idempotency_key`, `dispatch_token` (`UUID`), `dispatch_generation`, `attempt_count`, `max_attempts`, `backoff_base_seconds`.
  - `locked_by`, `locked_at`, `lock_expires_at`, `next_retry_at`, `queued_at`, `last_dispatched_at`, `started_at`, `completed_at`, `failed_at`, `error_summary`, `result_summary` (`JSONB`), `created_by_user_id`.
  - *Indexes*: `ix_background_jobs_inst_status_created`, partial `ix_background_jobs_processing_lock_exp` (`status = 'PROCESSING'`), partial `ix_background_jobs_queued_at` (`status = 'QUEUED'`), and partial unique `uq_background_jobs_active_idempotency`.
- **`job_outbox`**:
  - `id`: `BIGINT GENERATED ALWAYS AS IDENTITY` (Primary Key), `job_id`: `UUID` (UNIQUE FK $\to$ `background_jobs.id` ON DELETE CASCADE), `institution_id`: `UUID` (FK $\to$ `institutions.id`).
  - `queue_name`, `payload` (`JSONB`), `status` (`READY`, `CLAIMED`), `claim_token`, `claim_expires_at`, `claimed_at`, `scheduled_at`, `created_at`.
  - *Indexes*: `ix_job_outbox_scheduled_id`, `ix_job_outbox_institution_id`.
- **`job_attempts`**:
  - `id`: `UUID` (Primary Key), `job_id`: `UUID` (FK $\to$ `background_jobs.id` ON DELETE CASCADE), `institution_id`: `UUID`.
  - `attempt_number`, `worker_id`, `status` (`RUNNING`, `COMPLETED`, `FAILED`), `error_message`, `started_at`, `ended_at`, `execution_duration_ms`.
  - *Constraints & Indexes*: `uq_job_attempts_job_attempt_num`, `ix_job_attempts_inst_job`.
- **`study_materials` Extensions (Migration 0034)**:
  - Adds `ingestion_status` (`PENDING`, `QUEUED`, `PROCESSING`, `COMPLETED`, `FAILED`, `SKIPPED`), `ingestion_job_id` (FK $\to$ `background_jobs.id` ON DELETE SET NULL), `ingestion_error`, and `ingested_at`, indexed by `ix_study_materials_ingestion_job_id`.

### 6.6 Phase 7 Performance Composite Indexes (Migration 0035)
Migration `0035_f6a7b8c9d0e1` adds 9 multi-tenant composite B-Tree indexes grounded in PG16 `EXPLAIN (ANALYZE, BUFFERS)` query plans across observability, background job, and academic listing tables:
- **`llm_usage_logs`**: `ix_llm_usage_logs_inst_created (institution_id, created_at)`, `ix_llm_usage_logs_inst_provider_created (institution_id, provider, created_at)`
- **`audit_logs`**: `ix_audit_logs_inst_created (institution_id, created_at)`
- **`agent_trace_logs`**: `ix_agent_trace_logs_inst_created (institution_id, created_at)`, `ix_agent_trace_logs_inst_trace_step (institution_id, trace_id, step_order)`
- **`background_jobs`**: `ix_background_jobs_inst_created (institution_id, created_at)`
- **`job_attempts`**: `ix_job_attempts_inst_started (institution_id, started_at)`
- **`study_materials`**: `ix_study_materials_inst_created (institution_id, created_at)`
- **`homework_submissions`**: `ix_homework_sub_inst_created (institution_id, created_at)`


