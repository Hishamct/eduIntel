"""
backend/app/jobs/crypto.py

Authenticated ephemeral envelope encryption for security-sensitive job payloads
(e.g. password reset and admin activation tokens) so plaintext secrets are
never stored in PostgreSQL `background_jobs.payload` or `job_outbox.payload`.
"""

from __future__ import annotations

import base64
import json
import os
import time
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.core.config import settings
from app.jobs.registry import NonRetryableJobError

_HKDF_INFO = b"eduintel-phase6-3-job-envelope-v1"


def _derive_envelope_key() -> bytes:
    secret = settings.JWT_SECRET_KEY.encode("utf-8")
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=_HKDF_INFO,
    )
    return hkdf.derive(secret)


def encrypt_token_envelope(data: dict[str, Any]) -> str:
    """Encrypts a token-bearing dict using AES-256-GCM with an HKDF-derived key."""
    envelope_body = dict(data)
    envelope_body.setdefault("issued_at", int(time.time()))
    plaintext = json.dumps(envelope_body, separators=(",", ":"), sort_keys=True).encode("utf-8")
    nonce = os.urandom(12)
    aesgcm = AESGCM(_derive_envelope_key())
    ciphertext = aesgcm.encrypt(nonce, plaintext, _HKDF_INFO)
    return base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")


def decrypt_token_envelope(envelope: str, *, max_age_seconds: int) -> dict[str, Any]:
    """
    Decrypts an AES-256-GCM token envelope and enforces strict age bounds.
    Raises NonRetryableJobError on tampering, corruption, or expiration.
    """
    if not envelope or envelope == "[REDACTED]":
        raise NonRetryableJobError("Token envelope missing or already redacted")

    try:
        raw = base64.urlsafe_b64decode(envelope.encode("ascii"))
        if len(raw) <= 12:
            raise ValueError("Truncated ciphertext")
        nonce, ciphertext = raw[:12], raw[12:]
        aesgcm = AESGCM(_derive_envelope_key())
        plaintext = aesgcm.decrypt(nonce, ciphertext, _HKDF_INFO)
        data = json.loads(plaintext.decode("utf-8"))
    except Exception as exc:
        raise NonRetryableJobError("Failed to decrypt token envelope") from exc

    issued_at = data.get("issued_at")
    if not isinstance(issued_at, int | float):
        raise NonRetryableJobError("Token envelope missing issued_at timestamp")

    age = time.time() - float(issued_at)
    if age < -60 or age > max_age_seconds:
        raise NonRetryableJobError("Token envelope expired before delivery")

    return data
