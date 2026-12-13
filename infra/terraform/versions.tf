terraform {
  required_version = ">= 1.8.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.70"
    }
  }

  # Remote state template — uncomment & supply target state bucket/lock table in CI/prod:
  # backend "s3" {
  #   bucket         = "eduintel-terraform-state-prod"
  #   key            = "prod/ap-south-1/terraform.tfstate"
  #   region         = "ap-south-1"
  #   dynamodb_table = "eduintel-terraform-locks"
  #   encrypt        = true
  # }
}

provider "aws" {
  region = var.aws_region

  default_tags {
    tags = {
      Project     = var.project_name
      Environment = var.environment
      ManagedBy   = "terraform"
    }
  }
}
