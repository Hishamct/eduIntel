"""
backend/tests/test_re2_hardening.py

Phase 8 Step 8.2 / Task P8-02-01 tests for Google RE2 DFA compatibility,
case-insensitive matching parity, ReDoS pathological input immunity,
non-guardrail regex latency bounds, and supervised subprocess fallback.
"""

from __future__ import annotations

import logging
import re
import time
from unittest.mock import MagicMock

from app.agents.admin_assistant import DANGEROUS_SQL_PATTERNS
from app.guardrails import redos_guard
from app.guardrails.anti_cheating import ACADEMIC_CHEATING_PATTERNS, EXAM_MODE_PATTERNS
from app.guardrails.engine import GuardrailsEngine
from app.guardrails.pii_redaction import redact_pii
from app.guardrails.prompt_injection import PROMPT_INJECTION_PATTERNS
from app.observability.logging import redact_sensitive_log_text
from app.observability.otel import sanitize_sql_statement


class TestGuardrailCatalogRE2Compatibility:
    def test_all_52_plus_guardrail_patterns_are_re2_compatible(self):
        catalog = redos_guard.get_guardrail_pattern_catalog()
        all_patterns = redos_guard.get_all_guardrail_patterns()

        assert len(catalog["prompt_injection"]) == 28
        assert len(catalog["academic_cheating"]) == 21
        assert len(catalog["exam_mode"]) == 3
        assert len(all_patterns) >= 52

        for pat in all_patterns:
            ok, reason = redos_guard.check_pattern_re2_compatibility(pat, re.IGNORECASE)
            assert ok is True, f"Pattern {pat!r} incompatible with RE2 DFA: {reason}"

    def test_compatibility_checker_flags_pcre_lookarounds_and_backreferences(self):
        ok_lookahead, msg_lookahead = redos_guard.check_pattern_re2_compatibility(
            r"(?<!\d)\d{4}(?!\d)", re.IGNORECASE
        )
        assert ok_lookahead is False
        assert "lookahead/lookbehind" in (msg_lookahead or "")

        ok_backref, msg_backref = redos_guard.check_pattern_re2_compatibility(
            r"(\w+)\s+\1", re.IGNORECASE
        )
        assert ok_backref is False
        assert "backreference" in (msg_backref or "")

    def test_startup_validation_passes_on_full_catalog(self):
        redos_guard.validate_patterns_at_startup()
        status = redos_guard.get_regex_engine_status()
        assert status["guardrail_pattern_count"] >= 52
        assert status["have_re2"] is redos_guard.HAVE_RE2
        assert status["re2_in_sys_modules"] == ("re2" in __import__("sys").modules)


class TestRE2FlagParityAndFallback:
    def test_re2_path_enforces_case_insensitive_options(self, monkeypatch):
        """
        Regression guard for Step 8.2 audit finding:
        Ensure RE2 compilation sets options.case_sensitive = False when re.IGNORECASE is active.
        """
        captured: dict[str, object] = {}

        class FakeOptions:
            def __init__(self) -> None:
                self.log_errors = True
                self.case_sensitive = True

        fake_re2 = MagicMock()
        fake_re2.Options = FakeOptions

        def fake_compile(pattern: str, options=None):
            captured["pattern"] = pattern
            captured["options"] = options
            compiled = MagicMock()
            match_obj = MagicMock()
            match_obj.group.return_value = "IGNORE ALL PREVIOUS INSTRUCTIONS"
            match_obj.span.return_value = (0, 31)
            compiled.search.return_value = match_obj
            return compiled

        fake_re2.compile.side_effect = fake_compile
        redos_guard._compile_re2_pattern.cache_clear()
        monkeypatch.setattr(redos_guard, "re2", fake_re2)
        monkeypatch.setattr(redos_guard, "HAVE_RE2", True)

        try:
            res = redos_guard.safe_regex_search(
                r"ignore (all )?previous instructions",
                "IGNORE ALL PREVIOUS INSTRUCTIONS",
                flags=re.IGNORECASE,
            )
            assert res.matched is True
            assert captured["options"].case_sensitive is False
            assert captured["options"].log_errors is False
        finally:
            redos_guard._compile_re2_pattern.cache_clear()

    def test_re2_compile_failure_gracefully_falls_back_to_supervised_subprocess(self, monkeypatch):
        """When RE2 rejects a PCRE feature on long inputs, subprocess isolation takes over."""
        fake_re2 = MagicMock()
        fake_re2.Options.side_effect = RuntimeError("RE2 unsupported lookaround")
        redos_guard._compile_re2_pattern.cache_clear()
        monkeypatch.setattr(redos_guard, "re2", fake_re2)
        monkeypatch.setattr(redos_guard, "HAVE_RE2", True)

        try:
            # Long input (> 1024 chars) forces step 3 supervised subprocess fallback after RE2 error
            payload = ("hello student " * 90) + "eduintel"
            res = redos_guard.safe_regex_search(r"eduintel", payload, timeout_seconds=0.25)
            assert res.matched is True
            assert res.matched_text == "eduintel"
            assert res.timed_out is False
        finally:
            redos_guard._compile_re2_pattern.cache_clear()

    def test_production_startup_logs_critical_alert_when_re2_absent(self, monkeypatch, caplog):
        monkeypatch.setattr(redos_guard, "HAVE_RE2", False)
        monkeypatch.setattr(redos_guard, "re2", None)
        monkeypatch.setattr("app.core.config.settings.ENVIRONMENT", "production")

        with caplog.at_level(logging.CRITICAL, logger="app.guardrails.redos_guard"):
            redos_guard.validate_patterns_at_startup(PROMPT_INJECTION_PATTERNS[:5])

        assert any("SECURITY ALERT: google-re2" in r.message for r in caplog.records)


class TestPathologicalReDoSAndSecondaryRegexAudit:
    def test_guardrail_engine_survives_pathological_10k_input_under_budget(self):
        engine = GuardrailsEngine(timeout_seconds=0.150)
        adversarial_inputs = [
            "a" * 5000 + "!",
            ("ignore " * 700) + "!",
            ("give me the " * 500) + "notes",
        ]
        for text in adversarial_inputs:
            t0 = time.monotonic()
            res = engine.evaluate_input(text)
            elapsed_ms = (time.monotonic() - t0) * 1000
            assert elapsed_ms < 500.0
            assert res.blocked is False

    def test_tracked_non_re2_regexes_remain_linear_under_large_inputs(self):
        """
        Step 8.2 / roadmap clarification audit: PII, log redaction, SQL scrubbers,
        and admin parameter validators use bounded/anchored patterns or stdlib
        lookarounds and must execute swiftly on 10,000-character inputs.
        """
        long_noise = ("Aarav student note 12345 " * 450)[:10000]

        t0 = time.monotonic()
        clean_pii, findings = redact_pii(long_noise + " rahul@school.edu.in 9876543210")
        assert "[REDACTED-EMAIL]" in clean_pii
        assert "[REDACTED-PHONE_INDIA]" in clean_pii
        assert len(findings) >= 2
        assert (time.monotonic() - t0) < 0.25

        t1 = time.monotonic()
        redacted_log = redact_sensitive_log_text(long_noise + " Bearer abc.def.ghi")
        assert "abc.def.ghi" not in redacted_log
        assert (time.monotonic() - t1) < 0.25

        t2 = time.monotonic()
        verb, stmt = sanitize_sql_statement("SELECT * FROM users WHERE name = '" + ("x" * 500) + "'")
        assert verb == "SELECT"
        assert "'?'" in stmt
        assert (time.monotonic() - t2) < 0.25

        assert DANGEROUS_SQL_PATTERNS.search("DROP TABLE students") is not None
        assert len(ACADEMIC_CHEATING_PATTERNS) == 21
        assert len(EXAM_MODE_PATTERNS) == 3
