"""
Core security utilities:
  - Password hashing with bcrypt (cost factor 12).
  - Session token generation and verification.
  - Fernet encryption key management (key file created on first use).
  - Log / response redaction.

Nothing in this module reads project files or calls Docker.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

import bcrypt
from cryptography.fernet import Fernet

from app.config import settings

logger = logging.getLogger(__name__)

# ── Redaction patterns ────────────────────────────────────────────────────────
# Applied to log lines and error messages before they leave the API.

_REDACT_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.DOTALL),
    re.compile(r"(?i)\b(?:set-cookie|cookie)[\"']?\s*[:=][^\r\n]*"),
    re.compile(r"(?i)\bauthorization[\"']?\s*[:=][^\r\n]*"),
    re.compile(r"(?i)\b(?:bearer|basic)\s+[a-z0-9._~+/=-]+"),
    re.compile(r"(?i)\b[a-z][a-z0-9+.-]{0,31}://[^\s/@]+:[^\s/@]+@"),
    re.compile(
        r"(?i)(?<![\w.-])[\w.-]{0,96}(?:password|passwd|pwd|secret|token|key|"
        r"stackpilot_session|auth)[\w.-]{0,96}[\"']?[ \t]*[=:][ \t]*"
        r"(?:\"(?:\\.|[^\"\\\r\n])*(?:\"|(?=\r?$))|'(?:\\.|[^'\\\r\n])*(?:'|(?=\r?$))|[^\s,;}]+)",
        re.MULTILINE,
    ),
]


def redact(text: str, max_len: int = 2000) -> str:
    """
    Replace secret-looking patterns in *text* with [redacted].
    Also caps the string at max_len characters.
    """
    for pattern in _REDACT_PATTERNS:
        text = pattern.sub("[redacted]", text)
    return text[:max_len]


# ── Password hashing ──────────────────────────────────────────────────────────

_BCRYPT_ROUNDS = 12


def hash_password(plain: str) -> str:
    """Return a bcrypt hash of *plain* (cost factor 12)."""
    return bcrypt.hashpw(plain.encode(), bcrypt.gensalt(rounds=_BCRYPT_ROUNDS)).decode()


def verify_password(plain: str, hashed: str) -> bool:
    """Return True if *plain* matches *hashed*."""
    try:
        return bcrypt.checkpw(plain.encode(), hashed.encode())
    except Exception:
        return False


# ── Session tokens ────────────────────────────────────────────────────────────

COOKIE_NAME = "stackpilot_session"
_TOKEN_BYTES = 32  # 256 bits of randomness


def generate_session_token() -> str:
    """Return a URL-safe base64 session token (never stored; only the hash is)."""
    return secrets.token_urlsafe(_TOKEN_BYTES)


def hash_token(token: str) -> str:
    """SHA-256 hex digest of a session token — this is what the DB stores."""
    return hashlib.sha256(token.encode()).hexdigest()


def session_expires_at() -> datetime:
    """Return the UTC expiry datetime for a new session."""
    return datetime.now(timezone.utc) + timedelta(hours=settings.session_ttl_hours)


# ── Fernet encryption key ─────────────────────────────────────────────────────
# Used for encrypting env values submitted at approval time (Phase 3).
# The key file is created here in Phase 1 so the file format is stable
# and no migration is needed when Phase 3 starts writing ciphertext rows.

_fernet_instance: Fernet | None = None


def _load_or_create_key() -> Fernet:
    global _fernet_instance
    if _fernet_instance is not None:
        return _fernet_instance

    key_path: Path = settings.secret_key_path
    if key_path.exists():
        key = key_path.read_bytes().strip()
    else:
        key = Fernet.generate_key()
        settings.ensure_data_dir()
        key_path.write_bytes(key)
        # Restrict to owner-read-only on platforms that support it.
        try:
            key_path.chmod(0o600)
        except OSError:
            pass  # Windows ACLs handled separately; best-effort here.
        logger.info("Generated new Fernet key at %s", key_path)

    _fernet_instance = Fernet(key)
    return _fernet_instance


def get_fernet() -> Fernet:
    """Return the shared Fernet instance, creating the key file if absent."""
    return _load_or_create_key()


def encrypt_value(plain: str) -> bytes:
    return get_fernet().encrypt(plain.encode())


def decrypt_value(ciphertext: bytes) -> str:
    return get_fernet().decrypt(ciphertext).decode()
