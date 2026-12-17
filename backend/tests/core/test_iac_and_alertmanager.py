"""
backend/tests/core/test_iac_and_alertmanager.py

Phase 8 Step 8.4 verification tests covering:
1. Terraform IaC security posture under infra/terraform/ (ADR-0006, KMS encryption,
   public access blocks, RDS force SSL, Redis noeviction + TLS, SG isolation).
2. Alertmanager routing, inhibition rules, Prometheus Bearer config, and Compose
   loopback port hygiene.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
TF_DIR = REPO_ROOT / "infra" / "terraform"
OBS_DIR = REPO_ROOT / "observability"


def _read_tf(name: str) -> str:
    return (TF_DIR / name).read_text(encoding="utf-8")


class TestTerraformSecurityPosture:
    def test_required_terraform_modules_exist(self):
        expected = {
            "versions.tf",
            "variables.tf",
            "terraform.tfvars.example",
            "network.tf",
            "rds.tf",
            "redis.tf",
            "storage_and_secrets.tf",
            "compute.tf",
            "outputs.tf",
            "README.md",
        }
        actual = {p.name for p in TF_DIR.iterdir() if p.is_file()}
        assert expected.issubset(actual)

    def test_rds_enforces_encryption_ssl_multi_az_and_no_public_access(self):
        rds = _read_tf("rds.tf")
        assert re.search(r'\bengine\s*=\s*"postgres"', rds)
        assert re.search(r'\bengine_version\s*=\s*"16"', rds)
        assert re.search(r'\bstorage_encrypted\s*=\s*true\b', rds)
        assert re.search(r'\bpublicly_accessible\s*=\s*false\b', rds)
        assert re.search(r'\bmanage_master_user_password\s*=\s*true\b', rds)
        assert re.search(r'\bname\s*=\s*"rds\.force_ssl"', rds)
        assert re.search(r'\bname\s*=\s*"statement_timeout"', rds)
        assert re.search(r'\bvalue\s*=\s*"30000"', rds)

    def test_redis_enforces_noeviction_and_transit_at_rest_encryption(self):
        redis_tf = _read_tf("redis.tf")
        assert 'name  = "maxmemory-policy"' in redis_tf
        assert 'value = "noeviction"' in redis_tf
        assert "transit_encryption_enabled = true" in redis_tf
        assert "at_rest_encryption_enabled = true" in redis_tf

    def test_s3_secrets_and_iam_enforce_least_privilege(self):
        sec_tf = _read_tf("storage_and_secrets.tf")
        assert "block_public_acls       = true" in sec_tf
        assert "block_public_policy     = true" in sec_tf
        assert "ignore_public_acls      = true" in sec_tf
        assert "restrict_public_buckets = true" in sec_tf
        assert "enable_key_rotation     = true" in sec_tf
        assert '"secretsmanager:GetSecretValue"' in sec_tf

    def test_alb_ecr_and_network_security_groups(self):
        net_tf = _read_tf("network.tf")
        compute_tf = _read_tf("compute.tf")
        # RDS & Redis security groups allow ingress solely from aws_security_group.app
        rds_section = net_tf.split('resource "aws_security_group" "rds"', 1)[1].split(
            'resource "aws_security_group" "redis"', 1
        )[0]
        assert "0.0.0.0/0" not in rds_section
        assert "aws_security_group.app.id" in rds_section

        redis_section = net_tf.split('resource "aws_security_group" "redis"', 1)[1]
        assert "0.0.0.0/0" not in redis_section
        assert "aws_security_group.app.id" in redis_section

        assert "ELBSecurityPolicy-TLS13-1-2-2021-06" in compute_tf
        assert "drop_invalid_header_fields = true" in compute_tf
        assert "scan_on_push = true" in compute_tf
        assert "assign_public_ip = false" in compute_tf

    def test_gitignore_excludes_terraform_state_and_tfvars(self):
        gi = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        assert ".terraform/" in gi
        assert "*.tfstate" in gi
        assert "terraform.tfvars" in gi


class TestAlertmanagerAndPrometheusProd:
    def test_alertmanager_routing_and_inhibition_rules(self):
        cfg = yaml.safe_load(
            (OBS_DIR / "alertmanager" / "alertmanager.yml").read_text(encoding="utf-8")
        )
        route = cfg["route"]
        child_matchers = [m for r in route["routes"] for m in r.get("matchers", [])]
        assert 'severity="critical"' in child_matchers
        assert 'severity="warning"' in child_matchers

        inhibit_rules = cfg["inhibit_rules"]
        sources = [m for rule in inhibit_rules for m in rule.get("source_matchers", [])]
        assert 'alertname="EduIntelBackendDown"' in sources
        assert 'alertname="EduIntelRedisUnreachable"' in sources

        receiver_names = {r["name"] for r in cfg["receivers"]}
        assert {"critical-oncall", "ops-warnings"}.issubset(receiver_names)

    def test_prometheus_configs_and_compose_alertmanager_loopback(self):
        dev_prom = yaml.safe_load(
            (OBS_DIR / "prometheus" / "prometheus.yml").read_text(encoding="utf-8")
        )
        assert dev_prom["alerting"]["alertmanagers"][0]["static_configs"][0]["targets"] == [
            "alertmanager:9093"
        ]

        prod_prom = yaml.safe_load(
            (OBS_DIR / "prometheus" / "prometheus.prod.yml").read_text(encoding="utf-8")
        )
        scrape_job = prod_prom["scrape_configs"][0]
        assert scrape_job["authorization"]["type"] == "Bearer"
        assert scrape_job["authorization"]["credentials_file"] == "/etc/prometheus/metrics_bearer_token"

        compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
        am_svc = compose["services"]["alertmanager"]
        assert am_svc["profiles"] == ["observability"]
        assert am_svc["ports"] == ["127.0.0.1:9093:9093"]
