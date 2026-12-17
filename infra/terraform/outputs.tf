output "vpc_id" {
  description = "Provisioned VPC ID."
  value       = aws_vpc.main.id
}

output "alb_dns_name" {
  description = "Public ALB DNS name for Route53/Cloudflare CNAME."
  value       = aws_lb.main.dns_name
}

output "rds_endpoint" {
  description = "Private Multi-AZ PostgreSQL 16 endpoint."
  value       = aws_db_instance.postgres.endpoint
}

output "redis_primary_endpoint" {
  description = "Private TLS-enabled ElastiCache Redis primary endpoint."
  value       = aws_elasticache_replication_group.redis.primary_endpoint_address
}

output "storage_bucket_name" {
  description = "Private encrypted S3 bucket for uploads and DR backups."
  value       = aws_s3_bucket.storage.id
}

output "ecr_backend_repository_url" {
  description = "ECR push URL for eduintel-backend images."
  value       = aws_ecr_repository.backend.repository_url
}

output "ecr_frontend_repository_url" {
  description = "ECR push URL for eduintel-frontend images."
  value       = aws_ecr_repository.frontend.repository_url
}

output "secrets_arns" {
  description = "AWS Secrets Manager container ARNs for out-of-band credential population."
  value = {
    db_app                = aws_secretsmanager_secret.db_app.arn
    db_daemons            = aws_secretsmanager_secret.db_daemons.arn
    runtime_secrets       = aws_secretsmanager_secret.runtime_secrets.arn
    observability_secrets = aws_secretsmanager_secret.observability_secrets.arn
  }
}
