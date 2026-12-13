data "aws_caller_identity" "current" {}

resource "aws_kms_key" "eduintel" {
  description             = "Customer-managed KMS key for EduIntel RDS, ElastiCache, S3, and Secrets Manager"
  deletion_window_in_days = 30
  enable_key_rotation     = true
}

resource "aws_kms_alias" "eduintel" {
  name          = "alias/${local.name_prefix}-kms"
  target_key_id = aws_kms_key.eduintel.key_id
}

# ------------------------------------------------------------------------------
# Private S3 Storage (Student Uploads / Study Materials & DR Backups)
# ------------------------------------------------------------------------------
resource "aws_s3_bucket" "storage" {
  bucket = "${local.name_prefix}-storage-${data.aws_caller_identity.current.account_id}"
}

resource "aws_s3_bucket_public_access_block" "storage" {
  bucket                  = aws_s3_bucket.storage.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_versioning" "storage" {
  bucket = aws_s3_bucket.storage.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "storage" {
  bucket = aws_s3_bucket.storage.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm     = "aws:kms"
      kms_master_key_id = aws_kms_key.eduintel.arn
    }
    bucket_key_enabled = true
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "storage" {
  bucket = aws_s3_bucket.storage.id

  rule {
    id     = "archive-old-backups"
    status = "Enabled"

    filter {
      prefix = "backups/"
    }

    transition {
      days          = 30
      storage_class = "STANDARD_IA"
    }

    transition {
      days          = 90
      storage_class = "GLACIER_IR"
    }
  }
}

# ------------------------------------------------------------------------------
# AWS Secrets Manager Containers (Values Populated Out-of-Band; Never in Git)
# ------------------------------------------------------------------------------
resource "aws_secretsmanager_secret" "db_app" {
  name                    = "${local.name_prefix}/db/app"
  description             = "eduintel_app PostgreSQL DSN (NOBYPASSRLS)"
  kms_key_id              = aws_kms_key.eduintel.arn
  recovery_window_in_days = 7
}

resource "aws_secretsmanager_secret" "db_daemons" {
  name                    = "${local.name_prefix}/db/daemons"
  description             = "Separated DISPATCHER_DATABASE_URL, WORKER_DATABASE_URL, REAPER_DATABASE_URL"
  kms_key_id              = aws_kms_key.eduintel.arn
  recovery_window_in_days = 7
}

resource "aws_secretsmanager_secret" "runtime_secrets" {
  name                    = "${local.name_prefix}/runtime/secrets"
  description             = "JWT_SECRET_KEY, GEMINI_API_KEY, GROQ_API_KEY, SMTP_PASSWORD, REDIS_URL"
  kms_key_id              = aws_kms_key.eduintel.arn
  recovery_window_in_days = 7
}

resource "aws_secretsmanager_secret" "observability_secrets" {
  name                    = "${local.name_prefix}/observability/secrets"
  description             = "PROMETHEUS_METRICS_TOKEN, SENTRY_DSN, LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY"
  kms_key_id              = aws_kms_key.eduintel.arn
  recovery_window_in_days = 7
}

# ------------------------------------------------------------------------------
# Least-Privilege IAM Roles for ECS Fargate Execution & Runtime Tasks
# ------------------------------------------------------------------------------
resource "aws_iam_role" "ecs_execution" {
  name = "${local.name_prefix}-ecs-exec-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ecs-tasks.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy_attachment" "ecs_exec_managed" {
  role       = aws_iam_role.ecs_execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role_policy" "ecs_exec_secrets" {
  name = "${local.name_prefix}-ecs-read-secrets"
  role = aws_iam_role.ecs_execution.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = ["secretsmanager:GetSecretValue"]
        Resource = [
          aws_secretsmanager_secret.db_app.arn,
          aws_secretsmanager_secret.db_daemons.arn,
          aws_secretsmanager_secret.runtime_secrets.arn,
          aws_secretsmanager_secret.observability_secrets.arn,
        ]
      },
      {
        Effect   = "Allow"
        Action   = ["kms:Decrypt"]
        Resource = [aws_kms_key.eduintel.arn]
      }
    ]
  })
}

resource "aws_iam_role" "ecs_task" {
  name = "${local.name_prefix}-ecs-task-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ecs-tasks.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy" "ecs_task_s3" {
  name = "${local.name_prefix}-ecs-s3-access"
  role = aws_iam_role.ecs_task.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "s3:GetObject",
          "s3:PutObject",
          "s3:DeleteObject",
          "s3:ListBucket",
        ]
        Resource = [
          aws_s3_bucket.storage.arn,
          "${aws_s3_bucket.storage.arn}/*",
        ]
      },
      {
        Effect   = "Allow"
        Action   = ["kms:Encrypt", "kms:Decrypt", "kms:GenerateDataKey"]
        Resource = [aws_kms_key.eduintel.arn]
      }
    ]
  })
}
