"""Phase 7.5 verification tests for containerized OTel, Jaeger, Prometheus & Grafana stack."""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

from app.core.resilience import get_circuit_breaker
from app.jobs.telemetry import worker_metrics
from app.observability.metrics import (
    _ALL_CORE_METRICS,
    record_ai_call,
    record_ai_fallback,
    record_ai_quota_denial,
    record_http_request,
    render_all_prometheus_metrics,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
OBS_DIR = REPO_ROOT / "observability"

FORBIDDEN_PROMQL_LABELS = {
    "institution_id",
    "tenant_id",
    "user_id",
    "email",
    "request_id",
    "session_id",
    "trace_id",
    "prompt",
    "student_id",
    "teacher_id",
}

EXPECTED_DASHBOARD_FILES = [
    "01-system-health.json",
    "02-api-performance.json",
    "03-database-health.json",
    "04-redis-and-worker-queue.json",
    "05-ai-provider-performance.json",
    "06-llm-cost-and-quotas.json",
    "07-tenant-resource-usage.json",
    "08-error-trends.json",
]

METRIC_NAME_RE = re.compile(r"\beduintel_[a-z0-9_]+\b")


def _extract_exported_metric_names() -> set[str]:
    """Collect the authoritative set of `eduintel_*` metric names rendered by the backend."""
    # Ensure circuit breaker, AI, HTTP, and worker samples populate dynamic HELP/TYPE blocks.
    record_http_request("GET", "/health/ready", 200, 12.0)
    record_ai_call(
        provider="gemini",
        model="gemini-1.5-flash",
        operation="chat",
        outcome="ok",
        latency_ms=42.0,
        input_tokens=10,
        output_tokens=20,
    )
    record_ai_fallback(from_provider="gemini", to_provider="groq", operation="chat")
    record_ai_quota_denial(code="QUOTA_EXCEEDED", limit_type="daily_cost")
    get_circuit_breaker("gemini_llm")
    rendered = render_all_prometheus_metrics(
        worker_health_payload={
            "queue": {"name": "arq:queue", "depth": 0},
            "daemons": {
                "dispatcher": {"active_count": 1},
                "worker": {"active_count": 1},
                "reaper": {"active_count": 1},
            },
            "metrics": worker_metrics.snapshot(),
        }
    )

    known: set[str] = set()
    for line in rendered.splitlines():
        if not line or line.startswith("#"):
            continue
        metric_token = line.split("{", 1)[0].split(" ", 1)[0].strip()
        if metric_token.startswith("eduintel_"):
            known.add(metric_token)

    for metric in _ALL_CORE_METRICS:
        known.add(metric.name)

    # DB pool gauges only render when an engine pool inspects cleanly; keep explicit schema guarantee.
    known.update(
        {
            "eduintel_db_pool_size",
            "eduintel_db_pool_checked_in",
            "eduintel_db_pool_checked_out",
            "eduintel_db_pool_overflow",
            "eduintel_redis_pool_in_use",
            "eduintel_redis_pool_available",
        }
    )
    return known


def test_docker_compose_observability_profile_security_and_structure() -> None:
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]

    for svc_name in ("jaeger", "otel-collector", "prometheus", "grafana"):
        assert svc_name in services, f"Missing observability service: {svc_name}"
        svc = services[svc_name]
        assert svc.get("profiles") == ["observability"]
        for port_mapping in svc.get("ports", []):
            assert str(port_mapping).startswith("127.0.0.1:"), (
                f"Observability service {svc_name} port must bind strictly to 127.0.0.1: {port_mapping}"
            )

    grafana_env = services["grafana"]["environment"]
    assert "${GRAFANA_ADMIN_USER" in str(grafana_env["GF_SECURITY_ADMIN_USER"])
    assert "${GRAFANA_ADMIN_PASSWORD" in str(grafana_env["GF_SECURITY_ADMIN_PASSWORD"])
    assert str(grafana_env["GF_USERS_ALLOW_SIGN_UP"]).lower() == "false"

    volumes = compose["volumes"]
    assert "prometheus_data" in volumes
    assert "grafana_data" in volumes


def test_otel_collector_config_valid() -> None:
    cfg = yaml.safe_load((OBS_DIR / "otel-collector" / "config.yaml").read_text(encoding="utf-8"))
    otlp_protocols = cfg["receivers"]["otlp"]["protocols"]
    assert otlp_protocols["grpc"]["endpoint"] == "0.0.0.0:4317"
    assert otlp_protocols["http"]["endpoint"] == "0.0.0.0:4318"
    assert "memory_limiter" in cfg["processors"]
    assert "batch" in cfg["processors"]
    assert cfg["exporters"]["otlp/jaeger"]["endpoint"] == "jaeger:4317"

    traces_pipeline = cfg["service"]["pipelines"]["traces"]
    assert "otlp" in traces_pipeline["receivers"]
    assert "memory_limiter" in traces_pipeline["processors"]
    assert "batch" in traces_pipeline["processors"]
    assert "otlp/jaeger" in traces_pipeline["exporters"]


def test_prometheus_config_and_alerts_reference_valid_metrics() -> None:
    prom_cfg = yaml.safe_load((OBS_DIR / "prometheus" / "prometheus.yml").read_text(encoding="utf-8"))
    assert "/etc/prometheus/alerts.yml" in prom_cfg["rule_files"]
    scrape_jobs = {job["job_name"]: job for job in prom_cfg["scrape_configs"]}
    assert "eduintel-backend" in scrape_jobs
    assert scrape_jobs["eduintel-backend"]["metrics_path"] == "/metrics"

    alerts_cfg = yaml.safe_load((OBS_DIR / "prometheus" / "alerts.yml").read_text(encoding="utf-8"))
    rules = [rule for group in alerts_cfg["groups"] for rule in group["rules"]]
    alert_names = {rule["alert"] for rule in rules}
    expected_alerts = {
        "EduIntelBackendDown",
        "EduIntelHighAPIErrorRate",
        "EduIntelHighAPILatencyP95",
        "EduIntelDBPoolExhaustion",
        "EduIntelRedisUnreachable",
        "EduIntelWorkerDaemonMissing",
        "EduIntelExternalCircuitOpen",
        "EduIntelHighAIFallbackRate",
    }
    assert expected_alerts.issubset(alert_names)

    known_metrics = _extract_exported_metric_names()
    for rule in rules:
        expr = str(rule["expr"])
        for label in FORBIDDEN_PROMQL_LABELS:
            assert not re.search(rf"\b{label}\b", expr), f"Forbidden high-cardinality label {label} in {rule['alert']}"
        for metric_ref in METRIC_NAME_RE.findall(expr):
            assert metric_ref in known_metrics, f"Unknown metric {metric_ref} in alert {rule['alert']}"


def test_grafana_provisioning_and_eight_dashboards_valid() -> None:
    ds_cfg = yaml.safe_load(
        (OBS_DIR / "grafana" / "provisioning" / "datasources" / "datasources.yml").read_text(encoding="utf-8")
    )
    datasources = {ds["uid"]: ds for ds in ds_cfg["datasources"]}
    assert "eduintel-prometheus" in datasources
    assert datasources["eduintel-prometheus"]["isDefault"] is True
    assert datasources["eduintel-prometheus"]["url"] == "http://prometheus:9090"
    assert "eduintel-jaeger" in datasources
    assert datasources["eduintel-jaeger"]["url"] == "http://jaeger:16686"

    dash_prov = yaml.safe_load(
        (OBS_DIR / "grafana" / "provisioning" / "dashboards" / "dashboards.yml").read_text(encoding="utf-8")
    )
    assert dash_prov["providers"][0]["options"]["path"] == "/var/lib/grafana/dashboards"

    dashboards_dir = OBS_DIR / "grafana" / "dashboards"
    actual_files = sorted(p.name for p in dashboards_dir.glob("*.json"))
    assert actual_files == EXPECTED_DASHBOARD_FILES

    known_metrics = _extract_exported_metric_names()
    seen_uids: set[str] = set()
    seen_titles: set[str] = set()

    for filename in EXPECTED_DASHBOARD_FILES:
        data = json.loads((dashboards_dir / filename).read_text(encoding="utf-8"))
        uid = data["uid"]
        title = data["title"]
        assert uid not in seen_uids, f"Duplicate dashboard UID: {uid}"
        assert title not in seen_titles, f"Duplicate dashboard title: {title}"
        seen_uids.add(uid)
        seen_titles.add(title)

        panels = data["panels"]
        assert len(panels) >= 3, f"Dashboard {filename} has too few panels"
        for panel in panels:
            ds = panel.get("datasource")
            if ds:
                assert ds["uid"] in datasources, f"Invalid datasource uid in {filename}: {ds}"
            for target in panel.get("targets", []):
                expr = str(target.get("expr", ""))
                for label in FORBIDDEN_PROMQL_LABELS:
                    assert not re.search(rf"\b{label}\b", expr), (
                        f"Forbidden high-cardinality label {label} in {filename} panel {panel.get('title')}"
                    )
                for metric_ref in METRIC_NAME_RE.findall(expr):
                    assert metric_ref in known_metrics, (
                        f"Unknown metric {metric_ref} in {filename} panel {panel.get('title')}"
                    )
