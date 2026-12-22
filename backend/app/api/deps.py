"""
FastAPI dependencies for authentication.

Provides:
  - csrf_required   — checks X-StackPilot-Request header on mutating requests
  - get_current_user — resolves the session cookie to a User row
  - require_user    — alias that raises 401 when no session
  - LoginRateLimiter — in-process rate limit for failed logins
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Annotated

from fastapi import Cookie, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.core.security import COOKIE_NAME, hash_token
from app.config import settings
from app.db.models import User, UserSession
from app.db.session import get_db

logger = logging.getLogger(__name__)

# ── CSRF protection ───────────────────────────────────────────────────────────
# All mutating routes (POST, DELETE) must include this header.
# SameSite=Lax on the cookie means cross-site POST won't attach the cookie, but
# an attacker on the same origin can still forge requests, so we double-check.

CSRF_HEADER = "X-StackPilot-Request"
CSRF_HEADER_VALUE = "1"


def csrf_required(request: Request) -> None:
    """
    Dependency for all POST and DELETE routes.
    Returns 403 CSRF_HEADER_MISSING if the custom header is absent.
    """
    if request.headers.get(CSRF_HEADER) != CSRF_HEADER_VALUE:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "CSRF_HEADER_MISSING",
                    "message": f"Header '{CSRF_HEADER}: {CSRF_HEADER_VALUE}' is required."},
        )


# ── Session resolution ────────────────────────────────────────────────────────

def _resolve_session(
    db: Session,
    token: str | None,
) -> User | None:
    """
    Look up the session cookie token in the database.
    Returns the User if the session is valid and not expired/revoked.
    Returns None otherwise (caller decides whether to raise).
    """
    if not token:
        return None
    token_hash = hash_token(token)
    now = datetime.now(timezone.utc)

    session: UserSession | None = (
        db.query(UserSession)
        .filter(
            UserSession.token_hash == token_hash,
            UserSession.expires_at > now,
            UserSession.revoked_at.is_(None),
        )
        .first()
    )
    if session is None or session.boot_id != (settings.boot_id or None):
        return None
    return session.user


def get_optional_user(
    db: Annotated[Session, Depends(get_db)],
    stackpilot_session: Annotated[str | None, Cookie(alias=COOKIE_NAME)] = None,
) -> User | None:
    """Return the current User or None if not authenticated."""
    return _resolve_session(db, stackpilot_session)


def get_current_user(
    user: Annotated[User | None, Depends(get_optional_user)],
) -> User:
    """
    Raise 401 UNAUTHENTICATED if there is no valid session.
    Use this as a dependency on all protected routes.
    """
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "UNAUTHENTICATED",
                    "message": "Authentication required."},
        )
    return user


# ── Login rate limiter ────────────────────────────────────────────────────────
# In-process only — no Redis. Resets on API restart (acceptable for MVP).
# Limit: 10 failures per username per 15 minutes.

_RATE_WINDOW_SECONDS = 900   # 15 minutes
_RATE_MAX_FAILURES = 10

# {username_lower: [(timestamp, ...], ...]}
_failure_log: dict[str, list[float]] = defaultdict(list)


class LoginRateLimiter:
    @staticmethod
    def check(username: str) -> None:
        """Raise 429 if this username has too many recent failures."""
        key = username.lower()
        now = time.monotonic()
        cutoff = now - _RATE_WINDOW_SECONDS
        # Prune old entries
        _failure_log[key] = [t for t in _failure_log[key] if t > cutoff]
        if len(_failure_log[key]) >= _RATE_MAX_FAILURES:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={"code": "LOGIN_RATE_LIMITED",
                        "message": "Too many failed login attempts. Try again later."},
            )

    @staticmethod
    def record_failure(username: str) -> None:
        _failure_log[username.lower()].append(time.monotonic())

    @staticmethod
    def clear(username: str) -> None:
        _failure_log.pop(username.lower(), None)
