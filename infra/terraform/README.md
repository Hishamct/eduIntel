# EduIntel AI — AWS Production Terraform Infrastructure (`ap-south-1`)

Implements the target AWS topology defined in **ADR-0006** and **Phase 8 Step 8.4**:
- Isolated VPC (`10.20.0.0/16`) across 2 AZs (`ap-south-1a`, `ap-south-1b`) with private data/compute subnets and S3 Gateway Endpoint.
- **RDS Multi-AZ PostgreSQL 16** (`rds.force_ssl=1`, `statement_timeout=30000`, KMS encryption, 14-day PITR backups, `deletion_protection=true`, Secrets Manager master secret).
- **ElastiCache Redis 7.1** (`maxmemory-policy=noeviction`, `transit_encryption_enabled=true`, `at_rest_encryption_enabled=true`, Multi-AZ failover).
- **Private KMS-Encrypted S3 Bucket** with all 4 public access blocks enabled + archival lifecycle rules.
- **AWS Secrets Manager + Least-Privilege IAM** for ECS Fargate (`backend-api` + `otel-collector` sidecar, and `dispatcher`/`worker`/`reaper` tasks).
- **ALB (`ELBSecurityPolicy-TLS13-1-2-2021-06`) + ECR (`scan_on_push=true`, immutable tags)**.

## Quick Validation & Deployment Commands

```bash
cp terraform.tfvars.example terraform.tfvars
# Supply ACM ARN and inject Redis auth via environment (never commit plaintext secrets):
export TF_VAR_redis_auth_token="$(openssl rand -base64 32)"

terraform fmt -check -recursive
terraform init
terraform plan -out=tfplan
terraform apply tfplan
```
