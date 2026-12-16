# EduIntel AI — Backup and Disaster Recovery Runbook

This document details the backup procedures, artifact manifests, checksum verification, and proven restoration runbooks for EduIntel AI on branch `develop/production-readiness`.

---

## 1. Disaster Recovery Objectives

- **Recovery Point Objective (RPO)**: $< 24\text{ hours}$ (Daily scheduled snapshots) during current local development; $< 5\text{ minutes}$ after transitioning to AWS RDS / Supabase with continuous WAL archiving in Phase 8.
- **Recovery Time Objective (RTO)**: $< 15\text{ minutes}$ from backup archive to full service resumption.

---

## 2. Comprehensive Backup Scope (5 Core Datasets)

A complete EduIntel backup archive captures five independent persistence components:

```mermaid
graph TD
    BackupBundle["EduIntel Complete Backup Archive<br><i>eduintel-backup-20261030/</i>"]
    
    BackupBundle --> D1["1. PostgreSQL Logical Dumps<br><i>postgres/eduintel_20261030.dump & .sql.gz</i>"]
    BackupBundle --> D2["2. ChromaDB Vector Store<br><i>chroma_data/ directory & HNSW indexes</i>"]
    BackupBundle --> D3["3. Uploaded Documents<br><i>uploads/homework/ & uploads/study_materials/</i>"]
    BackupBundle --> D4["4. MLflow Experiment Data<br><i>mlflow/mlflow.db & mlflow/mlruns/</i>"]
    BackupBundle --> D5["5. Trained ML Models<br><i>ml_models/at_risk_model & weak_topic_model (.joblib)</i>"]
    BackupBundle --> D6["6. Verification Manifest<br><i>MANIFEST.json & checksums.sha256 (38 files)</i>"]
```

---

## 3. Verified Backup Verification Drill Results & Verification Levels

During the baseline audit, a drill was executed against `/home/dell/eduintel-backups/eduintel-backup-20261030/` to test recoverability. To ensure rigorous engineering transparency, the exact level of verification performed for each component is explicitly distinguished below:

### 3.1. Level-by-Level Verification Matrix

| Verification Scope | Target Component | Exact Verification Performed | Status | Evidence & Metrics |
|---|---|---|:---:|---|
| **1. Backup Integrity Verification** | Complete Archive | Cryptographic checksums verified using `sha256sum -c checksums.sha256`. Custom PostgreSQL dump inspected with `pg_restore --list`. | 🟢 **VERIFIED** | 38 / 38 files passed SHA-256 verification (0 mismatches). Dump archive header valid. |
| **2. PostgreSQL Restore Verification** | Relational Database | Custom dump restored into an isolated temporary container (`eduintel-restore-verify-db`) on port 5433 with dedicated volume `eduintel_temp_restore_vol`. Active dev database was NOT overwritten. | 🟢 **RESTORE TESTED** | 20 tables checked. Total 209,796 records restored with 100% parity. Five representative SQL queries passed. |
| **3. ChromaDB Verification** | Vector Store | Vector index files extracted to an isolated directory (`/tmp/test_chroma_verify`) and queried via `chromadb.PersistentClient`. | 🟢 **ISOLATED VERIFIED** | 2 collections loaded: `study_materials` (38 items) and `portal_help_docs` (6 items). Total 44 items. HNSW graphs valid. |
| **4. Uploaded-File Readability Checks** | Physical Attachments | Inspected 15 physical PDF and PNG files in `uploads/homework/` and `uploads/study_materials/`. | 🟢 **READABILITY CHECKED**| All 15 files verified non-empty, readable, and mapped to database submissions. |
| **5. Model Loading Checks** | Machine Learning Models | Loaded `at_risk_model.joblib` and `weak_topic_model.joblib` using Python `joblib.load()`. | 🟢 **LOADING VERIFIED** | Both model binaries deserialized successfully into valid dictionaries and trained `XGBClassifier` instances. |
| **6. MLflow Inspection** | Experiment Tracking | Queried `mlflow/mlflow.db` SQLite database directly for experiment runs and evaluation metrics. | 🟡 **INSPECTED ONLY** | 4 completed runs and 24 metrics identified. Artifact files in `mlruns/1/` inspected. **Live restoration into a running MLflow server was NOT tested.** |
| **7. Full Disaster Recovery Testing** | End-to-End System | Complete end-to-end automated disaster recovery drill across all 4 persistence tiers simultaneously using `scripts/restore.sh`. | 🟢 **LEVEL 4 VERIFIED** | Restored to isolated sandbox (port 5433). 22 tables verified, ChromaDB documents retrieved, non-empty upload SHA-256 matched, XGBoost model predictions validated. |

### 3.2. Automated Phase 3 Disaster Recovery Capabilities (Achieved)
1. **Automated Quiescent Backup CLI (`scripts/backup.sh`)**: Single-command execution capturing consistent snapshots across PostgreSQL (`-Fc`), ChromaDB (quiescent WAL checkpoint), physical uploads, and ML models under deployment-wide quiescence.
2. **Authenticated Encryption (AES-256-GCM)**: All backup archives are encrypted with 256-bit AES-GCM (AEAD) using a unique 96-bit nonce and 128-bit authentication tag.
3. **Automated Recovery CLI (`scripts/restore.sh`)**: Verifies the GCM authentication tag before extraction, enforces target isolation (default sandbox on port 5433), validates transaction markers, and measures empirical RTO/RPO.
4. **Level 4 Cross-Engine DR Drill**: Proven multi-engine restoration with an empirical RTO of **4 seconds** and an empirical RPO of **39 seconds**.

---

## 4. Verified Backup Archive Structure

Our production backup archives created by `scripts/backup.sh` are stored under `backups/`:

```
backups/
├── .backup_key.hex                        # Sourced 256-bit AES key (permissions 600)
├── backup_<timestamp>_<id>.manifest.json  # Public cryptographic audit manifest
└── backup_<timestamp>_<id>.tar.gz.enc     # AES-256-GCM Authenticated Encrypted Archive
```

Inside the encrypted bundle:
```
staging/
├── MANIFEST.json                          # Full metadata, checksums, and table counts
├── db/
│   └── eduintel.dump                      # PostgreSQL Custom Dump (-Fc format)
├── chromadb/
│   ├── chroma.sqlite3                     # WAL-checkpointed SQLite vector database
│   └── <uuid>/                            # HNSW segment index directories
├── uploads/
│   ├── homework/                          # Student assignment attachments
│   └── study_materials/                   # Study materials and diagrams
└── ml_models/
    ├── at_risk_model.joblib               # Student at-risk classifier
    ├── weak_topic_model.joblib            # Weak topic classifier
    └── mlruns/                            # MLflow experiment lineages and artifacts
```

---

## 5. Automated Operational Runbooks

### 5.1. Creating an Authenticated Backup (`scripts/backup.sh`)
```bash
./scripts/backup.sh
```
**Execution Lifecycle (Hardened in Phase 8 Step 8.5):**
1. Resolves Compose `postgres` container and DB credentials dynamically (`POSTGRES_CONTAINER` / `.env`).
2. Records workload-grounded transaction marker in PostgreSQL (`dr_helper.py record-marker`).
3. Engages deployment-wide quiescence (`MAINTENANCE_FLAG_PATH` = `/tmp/eduintel_maintenance.flag`) pausing HTTP mutating writes (`main.py`) **and** `OutboxDispatcher` / `JobReaper` DB sweeps cleanly.
4. Polls PostgreSQL `pg_stat_activity` to verify 0 active writes.
5. Captures PostgreSQL `-Fc` dump, WAL-checkpointed ChromaDB snapshot, `uploads/`, and **full ML artifact directory** (`*.joblib`, Ed25519 `*_manifest.json` + `.sig`, `*_reference_distribution.json`, `model_signing_public_key.pem`, `mlruns/`).
6. Releases quiescence in cleanup trap; writes resume across FastAPI and job daemons.
7. Encrypts tarball with AES-256-GCM (strict 256-bit key) and generates `MANIFEST.json` covering Phase 1–7 domain, FinOps, and job tables.

### 5.2. Testing Tamper Resistance (Cryptographic Gate)
```bash
# Verify that altering a single byte causes immediate decryption abortion
python3 -c "
import glob
latest = sorted(glob.glob('backups/*.tar.gz.enc'))[-1]
data = bytearray(open(latest, 'rb').read())
data[50] ^= 0xFF
open('/tmp/tampered.tar.gz.enc', 'wb').write(data)
"
./scripts/restore.sh --bundle /tmp/tampered.tar.gz.enc
# Expected: Exit code 2 (Authentication Tag Verification Failed; 0 bytes written to disk)
```

### 5.3. Executing Level 4 Sandbox Disaster Recovery Drill (`scripts/restore.sh`)
```bash
# Safely restores to isolated container on port 5433 (eduintel-restore-sandbox)
./scripts/restore.sh
```
**Safety Policy & Post-Restore Checks:**
- Refuses to restore onto port `5432` or active DBs (`eduintel`, `production`, `postgres`) unless `--safety-override` and `CONFIRM_DANGEROUS_RESTORE="I_CONFIRM_OVERWRITE_ACTIVE_DATABASE"` are provided.
- Reconciles `alembic_version` against `MANIFEST.json` `alembic_head`, asserts `FORCE ROW LEVEL SECURITY` (`relforcerowsecurity`) across tenant tables (`>= 17`), validates Ed25519 manifest signatures + SHA-256 hashes on restored ML models (`--require-ml-signatures`), runs functional ChromaDB `PersistentClient` retrieval, verifies upload SHA-256s, and reports empirical RTO & RPO.

### 5.4. Level 4 DR Drill Verified Results
- **Empirical RTO:** 4 seconds (Target: < 900s / 15m) — $225\times$ faster than target.
- **Empirical RPO:** 39 seconds (Target: < 86400s / 24h) — $2215\times$ faster than target.
- **Primary Database Impact:** 0 downtime, port 5432 completely untouched.
- **Cross-Engine Functional Validation:**
  - Relational: 22 tables restored (21 application domain tables + 1 operational `backup_recovery_markers` audit table). Sample institution retrieved.
  - ChromaDB: 2 collections (`portal_help_docs`, `study_materials`), 44 embeddings. Document content retrieved via `chromadb.PersistentClient`.
  - Uploads: Non-empty file (`study_materials/sample_syllabus.txt`, 200 bytes) restored with 100% SHA-256 match.
  - ML Models: `at_risk_model.joblib` and `weak_topic_model.joblib` loaded; functional inference executed via `XGBClassifier.predict(df)`.

---

## 6. Cloud Production Recovery Runbooks (AWS RDS PITR, S3 KMS & Redis Failover)

Aligned with Phase 8 Step 8.4 Terraform ([`infra/terraform/rds.tf`](../../infra/terraform/rds.tf), [`redis.tf`](../../infra/terraform/redis.tf), [`storage_and_secrets.tf`](../../infra/terraform/storage_and_secrets.tf)):

### 6.1. AWS RDS PostgreSQL 16 Point-in-Time Recovery (PITR)
`aws_db_instance.postgres` maintains `backup_retention_period = 14` days of continuous WAL archiving encrypted under `aws_kms_key.eduintel` (`ap-south-1`, Multi-AZ).
1. **Determine Recovery Timestamp (UTC):** Identify incident timestamp just prior to accidental `DROP`/corruption using `audit_logs`, Sentry timestamps, or CloudWatch RDS logs.
2. **Provision PITR Clone (Non-Destructive):**
   ```bash
   aws rds restore-db-instance-to-point-in-time \
     --source-db-instance-identifier eduintel-prod-postgres \
     --target-db-instance-identifier eduintel-prod-postgres-pitr \
     --restore-time 2026-12-13T12:00:00Z \
     --db-subnet-group-name eduintel-prod-pg-subnet-group \
     --vpc-security-group-ids <rds_sg_id> \
     --db-parameter-group-name eduintel-prod-pg16-params \
     --no-publicly-accessible
   ```
3. **Wait & Verify Schema/RLS Parity:**
   ```bash
   aws rds wait db-instance-available --db-instance-identifier eduintel-prod-postgres-pitr
   ```
   Connect over VPC bastion/ECS one-off task with SSL (`rds.force_ssl = 1`) and confirm:
   - `SELECT version_num FROM alembic_version;` matches deployed container release.
   - All tenant tables retain `relforcerowsecurity = true` (`FORCE ROW LEVEL SECURITY`).
   - Phase 6 least-privilege roles (`eduintel_app`, `eduintel_job_definer`, `eduintel_dispatcher`, `eduintel_worker`, `eduintel_reaper`) exist and pass preflight.
4. **Cut Over Application Traffic:**
   - Pause `backend_api` & `workers` ECS desired count -> swap RDS endpoint in Secrets Manager (`eduintel-prod/db/app` and `eduintel-prod/db/daemons`) or rename DB instances -> scale services back up -> verify `/health`, `/health/redis`, `/health/workers`.

### 6.2. KMS S3 Storage & ML Bundle Restoration
`aws_s3_bucket.storage` enforces bucket versioning (`Enabled`), KMS SSE (`aws:kms`), and Glacier Instant Retrieval lifecycle (`90d`).
- **Restore Encrypted DR Bundle:** `aws s3 cp s3://<bucket>/backups/<bundle>.tar.gz.enc /tmp/restore.tar.gz.enc` and decrypt via `scripts/dr_helper.py decrypt`.
- **Point-in-Time Object Version Recovery:** For accidental `uploads/` overwrites or deletes, list S3 object versions (`aws s3api list-object-versions --bucket <bucket> --prefix uploads/`) and copy prior non-delete-marker versions.
- **ML Signing Integrity Gate:** Before mounting restored `.joblib` models, run `scripts/dr_helper.py verify-restored-data --require-ml-signatures` to confirm `model_signing_public_key.pem` + `*_manifest.json.sig` match the production pinned trust-anchor fingerprint (`ML_MODEL_TRUSTED_KEY_FINGERPRINTS`).

### 6.3. ElastiCache Redis 7.1 Loss / Failover Recovery
Redis in EduIntel is strictly ephemeral (`--maxmemory-policy noeviction`):
1. ElastiCache Multi-AZ automatic failover promotes the replica within seconds (`RedisManager` reconnects cleanly without Uvicorn restarts).
2. If an entire Redis primary + replica cluster is replaced cold:
   - `JobReaper` (`app/jobs/reaper.py`) detects orphaned `QUEUED` jobs whose `queued_at` exceeds `JOB_LOST_QUEUED_THRESHOLD_SECONDS` (`120s`) via `fn_reap_lost_queued_jobs_batch` and re-emits them through PostgreSQL `job_outbox` without losing a single committed background job.
   - `RateLimiter` and `InstitutionalStreamManager` cleanly initialize fresh sliding windows/ZSETs.

---

## 7. Operational Boundaries & Escrow
1. **Multi-Container Quiescence Flag Scope:** In single-host Compose deployments, `/tmp/eduintel_maintenance.flag` pauses HTTP writes, `OutboxDispatcher`, and `JobReaper`. Across multi-task ECS Fargate deployments, coordinate cutovers via ECS service scaling (`desired_count = 0` on `workers` + ALB maintenance response) during RDS PITR endpoint cutover.
2. **Phase 08 Production Posture:** Continuous RDS PITR + KMS encrypted backups + IAM-restricted key escrow eliminate the legacy Phase 3 daily logical backup gap.

---

## 8. Phase 8 Step 8.5 Verified Level 4 DR Drill Results (2026-12-13)

- **Bidirectional Migration Harness (`./scripts/verify_migrations.sh`):**
  - Ephemeral DB `eduintel_migration_verify_0f521d95` (`0001 -> f6a7b8c9d0e1 -> base -> f6a7b8c9d0e1`) passed cleanly: **`37` tables**, **`33` `FORCE ROW LEVEL SECURITY` tables**, **`5` `SECURITY DEFINER` functions**, primary DB untouched.
- **Cryptographic Tamper Gate:**
  - Flipping 1 byte at offset `50` in `backup_20261213_125212Z_0544cb16.tar.gz.enc` caused `./scripts/restore.sh` to abort with **exit code `2`** (`AES-256-GCM Authentication Tag Verification Failed`) and zero bytes written to disk.
- **Full Level 4 Restore Drill (`./scripts/restore.sh` on Sandbox Port `5433`):**
  - **Empirical RTO:** **`8 seconds`** (Target: `< 900s` / `15m`)
  - **Empirical RPO:** **`62 seconds`** (Target: `< 86400s` local / continuous PITR in AWS RDS)
  - **Relational Verification:** **`38` application tables** restored at Alembic head `f6a7b8c9d0e1` (`33` `FORCE RLS` tables, `6` `SECURITY DEFINER` functions, transaction marker `f3654e15-1cee-4ee9-b818-8557a112754a` matched, `161` institutions, `741` users, `108,150` attendance rows, `62,484` homework rows, `22,000` exam rows, `20` study materials).
  - **ChromaDB Verification:** `2` collections (`portal_help_docs`, `study_materials`), **`44` embeddings**, functional `PersistentClient` retrieval verified.
  - **Uploads Verification:** `1` file (`study_materials/sample_syllabus.txt`, `201` bytes, SHA-256 `547dda4e...`) verified.
  - **ML Ed25519 Verification:** `at_risk_manifest.json` (`at_risk_model.joblib`) and `weak_topic_manifest.json` (`weak_topic_model.joblib`) passed detached Ed25519 signature (`key_id: eduintel-ml-signer-2026-v1`), SHA-256 checksum parity, and live `XGBClassifier` inference.


