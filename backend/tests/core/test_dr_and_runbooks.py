"""
backend/tests/core/test_dr_and_runbooks.py

Phase 8 Step 8.5 verification:
1. DR helper AEAD encryption/decryption, single-bit tamper rejection, and strict 256-bit key validation.
2. ChromaDB WAL checkpoint + HNSW segment copy integrity.
3. Restored ML artifact Ed25519 signature + SHA-256 reconciliation and tamper detection.
4. Worker quiescence (`OutboxDispatcher`, `JobReaper`) under shared maintenance mode.
5. Incident response & PITR runbook completeness against Alertmanager/Prometheus rules.
"""

from __future__ import annotations

import importlib.util
import shutil
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
DR_HELPER_PATH = REPO_ROOT / "scripts" / "dr_helper.py"


def _load_dr_helper():
    spec = importlib.util.spec_from_file_location("eduintel_dr_helper", DR_HELPER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["eduintel_dr_helper"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_dr_helper_rejects_short_keys_and_accepts_256bit_hex():
    dr = _load_dr_helper()
    hex_key = "a" * 64
    assert len(dr.get_key_bytes(hex_key)) == 32

    raw_32 = "k" * 32
    assert len(dr.get_key_bytes(raw_32)) == 32

    with pytest.raises(SystemExit) as exc:
        dr.get_key_bytes("too-short-secret")
    assert exc.value.code == 1


def test_dr_helper_aes_gcm_roundtrip_and_tamper_abort(tmp_path: Path):
    dr = _load_dr_helper()
    key_hex = "0123456789abcdef" * 4
    plain_in = tmp_path / "payload.bin"
    plain_in.write_bytes(b"eduintel-phase-8-5-confidential-backup-bundle" * 20)
    enc_out = tmp_path / "bundle.tar.gz.enc"
    dec_out = tmp_path / "restored.bin"

    dr.cmd_encrypt(SimpleNamespace(key=key_hex, input=str(plain_in), output=str(enc_out)))
    assert enc_out.is_file()

    dr.cmd_decrypt(SimpleNamespace(key=key_hex, input=str(enc_out), output=str(dec_out)))
    assert dec_out.read_bytes() == plain_in.read_bytes()

    tampered = tmp_path / "tampered.tar.gz.enc"
    tampered_dec = tmp_path / "should_not_exist.bin"
    raw = bytearray(enc_out.read_bytes())
    raw[24] ^= 0xFF
    tampered.write_bytes(bytes(raw))

    with pytest.raises(SystemExit) as exc:
        dr.cmd_decrypt(SimpleNamespace(key=key_hex, input=str(tampered), output=str(tampered_dec)))
    assert exc.value.code == 2
    assert not tampered_dec.exists()


def test_dr_helper_chroma_wal_checkpoint_and_segment_copy(tmp_path: Path):
    dr = _load_dr_helper()
    src = tmp_path / "chroma_src"
    dst = tmp_path / "chroma_dst"
    src.mkdir()
    (src / "seg-uuid-01").mkdir()
    (src / "seg-uuid-01" / "data_level0.bin").write_bytes(b"hnsw-segment")

    conn = sqlite3.connect(str(src / "chroma.sqlite3"))
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("CREATE TABLE collections (id TEXT PRIMARY KEY, name TEXT);")
    conn.execute("CREATE TABLE embeddings (id INTEGER PRIMARY KEY, collection_id TEXT);")
    conn.execute("INSERT INTO collections VALUES ('c1', 'study_materials');")
    conn.execute("INSERT INTO embeddings VALUES (1, 'c1');")
    conn.commit()
    conn.close()

    dr.cmd_checkpoint_chroma(SimpleNamespace(src=str(src), dst=str(dst)))
    assert (dst / "chroma.sqlite3").is_file()
    assert (dst / "seg-uuid-01" / "data_level0.bin").read_bytes() == b"hnsw-segment"


def test_dr_helper_ml_ed25519_verification_and_tamper_detection(tmp_path: Path):
    dr = _load_dr_helper()
    src_models = REPO_ROOT / "backend" / "app" / "ml" / "models"
    dst_models = tmp_path / "ml_models"
    shutil.copytree(src_models, dst_models)

    res = dr.verify_restored_ml_models(dst_models, require_signatures=True)
    assert res["status"] == "healthy", res
    assert len(res["manifest_signatures"]) == 2
    assert all(m["ed25519_verified"] and m["sha256_matched"] for m in res["manifest_signatures"])
    assert len(res["loaded"]) == 2
    assert all(m["ed25519_verified"] and m["functional_inference_verified"] for m in res["loaded"])

    # Corrupt a detached signature and verify fail-closed rejection
    sig_file = dst_models / "at_risk_manifest.json.sig"
    sig_file.write_text("AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA==")
    bad_res = dr.verify_restored_ml_models(dst_models, require_signatures=True)
    assert bad_res["status"] == "failed"
    assert bad_res["errors"]


@pytest.mark.asyncio
async def test_dispatcher_and_reaper_pause_in_maintenance_mode(tmp_path: Path, monkeypatch):
    from app.core.config import settings
    from app.jobs.dispatcher import OutboxDispatcher
    from app.jobs.reaper import JobReaper

    flag_file = tmp_path / "eduintel_maintenance.flag"
    flag_file.write_text("maintenance", encoding="utf-8")
    monkeypatch.setattr(settings, "MAINTENANCE_FLAG_PATH", str(flag_file))

    never_session_factory = AsyncMock(side_effect=AssertionError("DB session must not run while quiesced"))
    redis_mock = AsyncMock()

    dispatcher = OutboxDispatcher(session_factory=never_session_factory, redis_pool=redis_mock)
    assert await dispatcher.run_once() == 0

    reaper = JobReaper(session_factory=never_session_factory, redis_client=redis_mock)
    res = await reaper.run_once()
    assert res.stale_reaped_count == 0
    assert res.lost_queued_recovered_count == 0


def test_incident_runbook_covers_every_prometheus_alert():
    alerts_doc = yaml.safe_load((REPO_ROOT / "observability" / "prometheus" / "alerts.yml").read_text(encoding="utf-8"))
    alert_names = [
        rule["alert"]
        for group in alerts_doc["groups"]
        for rule in group["rules"]
    ]
    assert len(alert_names) == 8

    runbook = (REPO_ROOT / "docs" / "operations" / "incident-response-runbook.md").read_text(encoding="utf-8")
    for name in alert_names:
        assert f"`{name}`" in runbook, f"Missing incident runbook playbook for alert {name}"


def test_dr_scripts_and_pitr_runbook_contracts():
    backup_sh = (REPO_ROOT / "scripts" / "backup.sh").read_text(encoding="utf-8")
    restore_sh = (REPO_ROOT / "scripts" / "restore.sh").read_text(encoding="utf-8")
    verify_sh = (REPO_ROOT / "scripts" / "verify_migrations.sh").read_text(encoding="utf-8")
    dr_doc = (REPO_ROOT / "docs" / "operations" / "backup-and-recovery.md").read_text(encoding="utf-8")

    assert "app/ml/models" in backup_sh
    assert "*.sig" not in backup_sh  # Copies full directory items excluding __pycache__
    assert "--require-ml-signatures" in restore_sh
    assert "--min-rls-tables" in restore_sh
    assert "relforcerowsecurity" in verify_sh
    assert "secdef_fn_count" in verify_sh.lower()
    assert "restore-db-instance-to-point-in-time" in dr_doc
    assert "aws_kms_key.eduintel" in dr_doc
