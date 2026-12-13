resource "aws_ecr_repository" "backend" {
  name                 = "${local.name_prefix}-backend"
  image_tag_mutability = "IMMUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_repository" "frontend" {
  name                 = "${local.name_prefix}-frontend"
  image_tag_mutability = "IMMUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_cloudwatch_log_group" "ecs" {
  name              = "/ecs/${local.name_prefix}"
  retention_in_days = 30
  kms_key_id        = aws_kms_key.eduintel.arn
}

resource "aws_ecs_cluster" "main" {
  name = "${local.name_prefix}-cluster"

  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

# ------------------------------------------------------------------------------
# Application Load Balancer (TLS 1.3 Termination + HTTP -> HTTPS Redirect)
# ------------------------------------------------------------------------------
resource "aws_lb" "main" {
  name                       = "${local.name_prefix}-alb"
  internal                   = false
  load_balancer_type         = "application"
  security_groups            = [aws_security_group.alb.id]
  subnets                    = aws_subnet.public[*].id
  drop_invalid_header_fields = true
  enable_deletion_protection = var.deletion_protection
}

resource "aws_lb_target_group" "frontend" {
  name        = "${local.name_prefix}-fe-tg"
  port        = 80
  protocol    = "HTTP"
  target_type = "ip"
  vpc_id      = aws_vpc.main.id

  health_check {
    path                = "/"
    healthy_threshold   = 2
    unhealthy_threshold = 3
    interval            = 30
  }
}

resource "aws_lb_target_group" "backend" {
  name        = "${local.name_prefix}-be-tg"
  port        = 8000
  protocol    = "HTTP"
  target_type = "ip"
  vpc_id      = aws_vpc.main.id

  health_check {
    path                = "/health"
    healthy_threshold   = 2
    unhealthy_threshold = 3
    interval            = 30
  }
}

resource "aws_lb_listener" "http_redirect" {
  load_balancer_arn = aws_lb.main.arn
  port              = 80
  protocol          = "HTTP"

  default_action {
    type = "redirect"
    redirect {
      port        = "443"
      protocol    = "HTTPS"
      status_code = "HTTP_301"
    }
  }
}

resource "aws_lb_listener" "https" {
  load_balancer_arn = aws_lb.main.arn
  port              = 443
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = var.acm_certificate_arn

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.frontend.arn
  }
}

resource "aws_lb_listener_rule" "api_route" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 10

  condition {
    path_pattern {
      values = ["/api/*"]
    }
  }

  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.backend.arn
  }
}

# ------------------------------------------------------------------------------
# ECS Fargate Task Definitions (Backend API + Background Daemons + Frontend)
# ------------------------------------------------------------------------------
resource "aws_ecs_task_definition" "backend_api" {
  family                   = "${local.name_prefix}-backend-api"
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  cpu                      = "1024"
  memory                   = "2048"
  execution_role_arn       = aws_iam_role.ecs_execution.arn
  task_role_arn            = aws_iam_role.ecs_task.arn

  container_definitions = jsonencode([
    {
      name      = "backend"
      image     = "${aws_ecr_repository.backend.repository_url}:latest"
      essential = true
      portMappings = [
        { containerPort = 8000, protocol = "tcp" }
      ]
      environment = [
        { name = "ENVIRONMENT", value = var.environment },
        { name = "PREFLIGHT_STRICT_IN_PRODUCTION", value = "true" },
        { name = "LOG_FORMAT", value = "json" },
        { name = "OTEL_ENABLED", value = "true" },
        { name = "OTEL_EXPORTER_OTLP_ENDPOINT", value = "http://127.0.0.1:4317" },
        { name = "ENABLE_TENANT_AI_QUOTAS", value = "true" },
        { name = "ML_MODEL_TRUST_DEV_KEYS", value = "false" },
        { name = "LANGFUSE_LOG_CONTENT", value = "false" },
      ]
      secrets = [
        { name = "DATABASE_URL", valueFrom = "${aws_secretsmanager_secret.db_app.arn}:DATABASE_URL::" },
        { name = "DISPATCHER_DATABASE_URL", valueFrom = "${aws_secretsmanager_secret.db_daemons.arn}:DISPATCHER_DATABASE_URL::" },
        { name = "WORKER_DATABASE_URL", valueFrom = "${aws_secretsmanager_secret.db_daemons.arn}:WORKER_DATABASE_URL::" },
        { name = "REAPER_DATABASE_URL", valueFrom = "${aws_secretsmanager_secret.db_daemons.arn}:REAPER_DATABASE_URL::" },
        { name = "JWT_SECRET_KEY", valueFrom = "${aws_secretsmanager_secret.runtime_secrets.arn}:JWT_SECRET_KEY::" },
        { name = "GEMINI_API_KEY", valueFrom = "${aws_secretsmanager_secret.runtime_secrets.arn}:GEMINI_API_KEY::" },
        { name = "GROQ_API_KEY", valueFrom = "${aws_secretsmanager_secret.runtime_secrets.arn}:GROQ_API_KEY::" },
        { name = "SMTP_PASSWORD", valueFrom = "${aws_secretsmanager_secret.runtime_secrets.arn}:SMTP_PASSWORD::" },
        { name = "REDIS_URL", valueFrom = "${aws_secretsmanager_secret.runtime_secrets.arn}:REDIS_URL::" },
        { name = "PROMETHEUS_METRICS_TOKEN", valueFrom = "${aws_secretsmanager_secret.observability_secrets.arn}:PROMETHEUS_METRICS_TOKEN::" },
        { name = "SENTRY_DSN", valueFrom = "${aws_secretsmanager_secret.observability_secrets.arn}:SENTRY_DSN::" },
        { name = "LANGFUSE_PUBLIC_KEY", valueFrom = "${aws_secretsmanager_secret.observability_secrets.arn}:LANGFUSE_PUBLIC_KEY::" },
        { name = "LANGFUSE_SECRET_KEY", valueFrom = "${aws_secretsmanager_secret.observability_secrets.arn}:LANGFUSE_SECRET_KEY::" },
      ]
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = aws_cloudwatch_log_group.ecs.name
          awslogs-region        = var.aws_region
          awslogs-stream-prefix = "backend-api"
        }
      }
    },
    {
      name      = "otel-collector"
      image     = "otel/opentelemetry-collector-contrib:0.114.0"
      essential = false
      portMappings = [
        { containerPort = 4317, protocol = "tcp" },
        { containerPort = 4318, protocol = "tcp" }
      ]
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = aws_cloudwatch_log_group.ecs.name
          awslogs-region        = var.aws_region
          awslogs-stream-prefix = "otel-collector"
        }
      }
    }
  ])
}

resource "aws_ecs_task_definition" "workers" {
  family                   = "${local.name_prefix}-workers"
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  cpu                      = "1024"
  memory                   = "3072"
  execution_role_arn       = aws_iam_role.ecs_execution.arn
  task_role_arn            = aws_iam_role.ecs_task.arn

  container_definitions = jsonencode([
    {
      name      = "dispatcher"
      image     = "${aws_ecr_repository.backend.repository_url}:latest"
      command   = ["python", "-m", "app.jobs.dispatcher"]
      essential = true
      environment = [
        { name = "ENVIRONMENT", value = var.environment },
        { name = "LOG_FORMAT", value = "json" },
      ]
      secrets = [
        { name = "DATABASE_URL", valueFrom = "${aws_secretsmanager_secret.db_app.arn}:DATABASE_URL::" },
        { name = "DISPATCHER_DATABASE_URL", valueFrom = "${aws_secretsmanager_secret.db_daemons.arn}:DISPATCHER_DATABASE_URL::" },
        { name = "JWT_SECRET_KEY", valueFrom = "${aws_secretsmanager_secret.runtime_secrets.arn}:JWT_SECRET_KEY::" },
        { name = "REDIS_URL", valueFrom = "${aws_secretsmanager_secret.runtime_secrets.arn}:REDIS_URL::" },
      ]
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = aws_cloudwatch_log_group.ecs.name
          awslogs-region        = var.aws_region
          awslogs-stream-prefix = "dispatcher"
        }
      }
    },
    {
      name      = "worker"
      image     = "${aws_ecr_repository.backend.repository_url}:latest"
      command   = ["arq", "app.jobs.worker.WorkerSettings"]
      essential = true
      environment = [
        { name = "ENVIRONMENT", value = var.environment },
        { name = "LOG_FORMAT", value = "json" },
        { name = "ENABLE_TENANT_AI_QUOTAS", value = "true" },
      ]
      secrets = [
        { name = "DATABASE_URL", valueFrom = "${aws_secretsmanager_secret.db_app.arn}:DATABASE_URL::" },
        { name = "WORKER_DATABASE_URL", valueFrom = "${aws_secretsmanager_secret.db_daemons.arn}:WORKER_DATABASE_URL::" },
        { name = "JWT_SECRET_KEY", valueFrom = "${aws_secretsmanager_secret.runtime_secrets.arn}:JWT_SECRET_KEY::" },
        { name = "GEMINI_API_KEY", valueFrom = "${aws_secretsmanager_secret.runtime_secrets.arn}:GEMINI_API_KEY::" },
        { name = "GROQ_API_KEY", valueFrom = "${aws_secretsmanager_secret.runtime_secrets.arn}:GROQ_API_KEY::" },
        { name = "SMTP_PASSWORD", valueFrom = "${aws_secretsmanager_secret.runtime_secrets.arn}:SMTP_PASSWORD::" },
        { name = "REDIS_URL", valueFrom = "${aws_secretsmanager_secret.runtime_secrets.arn}:REDIS_URL::" },
      ]
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = aws_cloudwatch_log_group.ecs.name
          awslogs-region        = var.aws_region
          awslogs-stream-prefix = "worker"
        }
      }
    },
    {
      name      = "reaper"
      image     = "${aws_ecr_repository.backend.repository_url}:latest"
      command   = ["python", "-m", "app.jobs.reaper"]
      essential = true
      environment = [
        { name = "ENVIRONMENT", value = var.environment },
        { name = "LOG_FORMAT", value = "json" },
      ]
      secrets = [
        { name = "DATABASE_URL", valueFrom = "${aws_secretsmanager_secret.db_app.arn}:DATABASE_URL::" },
        { name = "REAPER_DATABASE_URL", valueFrom = "${aws_secretsmanager_secret.db_daemons.arn}:REAPER_DATABASE_URL::" },
        { name = "JWT_SECRET_KEY", valueFrom = "${aws_secretsmanager_secret.runtime_secrets.arn}:JWT_SECRET_KEY::" },
        { name = "REDIS_URL", valueFrom = "${aws_secretsmanager_secret.runtime_secrets.arn}:REDIS_URL::" },
      ]
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = aws_cloudwatch_log_group.ecs.name
          awslogs-region        = var.aws_region
          awslogs-stream-prefix = "reaper"
        }
      }
    }
  ])
}

resource "aws_ecs_service" "backend_api" {
  name            = "${local.name_prefix}-backend-api"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.backend_api.arn
  desired_count   = 2
  launch_type     = "FARGATE"

  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.app.id]
    assign_public_ip = false
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.backend.arn
    container_name   = "backend"
    container_port   = 8000
  }

  depends_on = [aws_lb_listener.https]
}

resource "aws_ecs_service" "workers" {
  name            = "${local.name_prefix}-workers"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.workers.arn
  desired_count   = 1
  launch_type     = "FARGATE"

  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.app.id]
    assign_public_ip = false
  }
}
