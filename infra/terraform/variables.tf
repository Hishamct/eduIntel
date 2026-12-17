variable "project_name" {
  type        = string
  description = "Short project identifier for resource naming."
  default     = "eduintel"
}

variable "environment" {
  type        = string
  description = "Target deployment environment (staging or production)."
  default     = "production"

  validation {
    condition     = contains(["staging", "production"], var.environment)
    error_message = "environment must be either 'staging' or 'production'."
  }
}

variable "aws_region" {
  type        = string
  description = "AWS region (ADR-0006 freezes ap-south-1 Mumbai for low-latency pilot schools)."
  default     = "ap-south-1"
}

variable "vpc_cidr" {
  type        = string
  description = "CIDR block for isolated production VPC."
  default     = "10.20.0.0/16"
}

variable "availability_zones" {
  type        = list(string)
  description = "Two AZs in ap-south-1 for Multi-AZ RDS and high-availability compute."
  default     = ["ap-south-1a", "ap-south-1b"]
}

variable "db_instance_class" {
  type        = string
  description = "RDS PostgreSQL 16 instance size."
  default     = "db.t4g.small"
}

variable "db_allocated_storage" {
  type        = number
  description = "Initial gp3 storage in GiB for RDS PostgreSQL 16."
  default     = 50
}

variable "db_max_allocated_storage" {
  type        = number
  description = "Autoscaling storage ceiling in GiB for RDS PostgreSQL 16."
  default     = 200
}

variable "db_multi_az" {
  type        = bool
  description = "Enable Multi-AZ synchronous standby on RDS PostgreSQL 16."
  default     = true
}

variable "db_backup_retention_days" {
  type        = number
  description = "Automated PITR backup retention period in days."
  default     = 14
}

variable "deletion_protection" {
  type        = bool
  description = "Prevent accidental RDS deletion in production."
  default     = true
}

variable "skip_final_snapshot" {
  type        = bool
  description = "Must remain false in production to capture final snapshot on termination."
  default     = false
}

variable "redis_node_type" {
  type        = string
  description = "ElastiCache Redis replication group node size."
  default     = "cache.t4g.micro"
}

variable "redis_num_cache_nodes" {
  type        = number
  description = "Cache node count (2 enables Multi-AZ automatic failover)."
  default     = 2
}

variable "redis_auth_token" {
  type        = string
  description = "ElastiCache Redis AUTH token injected via TF_VAR_redis_auth_token (never committed)."
  sensitive   = true
}

variable "domain_name" {
  type        = string
  description = "Primary production domain served via ALB / Caddy."
  default     = "eduintelai.in"
}

variable "acm_certificate_arn" {
  type        = string
  description = "ARN of AWS ACM TLS certificate attached to ALB HTTPS :443 listener."
}
