"""
Authentication routes — POST /api/v1/auth/*

Endpoints (all from API_DESIGN.md §1):
  POST /auth/setup    — first-time user creation (only when users table is empty)
  POST /auth/login    — verify credentials, set HttpOnly session cookie
  POST /auth/logout   — revoke current session
  GET  /auth/me       — return current user (no mutation, no CSRF needed)

Security controls applied:
  - CSRF header required on all POST routes (D4).
  - bcrypt cost factor 12 (security §6).
  - Session cookie: HttpOnly, SameSite=Lax, Path=/ (D4).
  - Audit row written for every login attempt (success and failure).
  - Rate limiting: 10 failed logins per 15 min per username.
  - Setup closes permanently after the first user exists.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import time
from datetime import datetime, timezone
from threading import Lock
from typing import Annotated
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.api.deps import (
    COOKIE_NAME,
    LoginRateLimiter,
    csrf_required,
    get_current_user,
)
from app.core.security import (
    generate_session_token,
    hash_password,
    hash_token,
    session_expires_at,
    verify_password,
)
from app.db.models import AuditEvent, User, UserSession
from app.db.session import get_db
from app.config import settings
from app.schemas.auth import LoginRequest, LoginResponse, MeResponse, SetupRequest, UserOut

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])
bootstrap_lock = Lock()

# ── Helpers ───────────────────────────────────────────────────────────────────

def _write_audit(
    db: Session,
    *,
    user_id: str | None,
    action: str,
    result: str,
    detail: dict,
) -> None:
    """Append an audit row. Failure to write fails the request (architecture §12)."""
    event = AuditEvent(
        user_id=user_id,
        action=action,
        result=result,
        detail_json=json.dumps(detail),
        created_at=datetime.now(timezone.utc),
    )
    db.add(event)
    db.commit()


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        path="/",
        secure=bool(settings.boot_id),
        max_age=None,  # session cookie — expires when browser closes
    )


def _create_session(db: Session, user: User, *, commit: bool = True) -> str:
    """Generate a token, persist its hash, return the raw token."""
    token = generate_session_token()
    session = UserSession(
        user_id=user.id,
        token_hash=hash_token(token),
        expires_at=session_expires_at(),
        created_at=datetime.now(timezone.utc),
        boot_id=settings.boot_id or None,
    )
    db.add(session)
    if commit:
        db.commit()
    return token


@router.post("/bootstrap", include_in_schema=False)
async def bootstrap(request: Request, db: Annotated[Session, Depends(get_db)]) -> Response:
    try:
        return await consume_bootstrap(request, db)
    except HTTPException as exc:
        if (exc.status_code == 403 and isinstance(exc.detail, dict) and exc.detail.get("code") == "BOOTSTRAP_DENIED"
                and settings.boot_id and request.headers.get("origin") == "null"
                and request.headers.get("sec-fetch-mode") == "navigate"
                and request.headers.get("sec-fetch-dest") == "document"):
            # A duplicate browser POST cannot mint a session. The normal root
            # page can use a valid cookie from the first successful navigation.
            return RedirectResponse("/", status_code=303, headers={"Cache-Control": "no-store"})
        raise


async def consume_bootstrap(request: Request, db: Session) -> Response:
    denied = HTTPException(403, detail={"code": "BOOTSTRAP_DENIED", "message": "Launch StackPilot from Windows to open a session."})
    if (not re.fullmatch(r"[a-f0-9]{32}", settings.boot_id)
            or request.headers.get("origin") != "null"
            or request.headers.get("content-type") != "application/x-www-form-urlencoded"):
        raise denied
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 256:
            raise denied
        body.extend(chunk)
    try:
        values = parse_qs(body.decode("ascii"), max_num_fields=1, strict_parsing=True)
        supplied = values["grant"][0]
    except (UnicodeError, ValueError, KeyError, IndexError):
        raise denied from None
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", supplied):
        raise denied
    manifest = settings.data_dir / f".bootstrap-{settings.boot_id}.json"
    with bootstrap_lock:
        try:
            grant = json.loads(manifest.read_text(encoding="utf-8"))
            if time.time() > grant["expires"] or not secrets.compare_digest(grant["digest"], hash_token(supplied)):
                raise denied
            manifest.unlink()
        except (OSError, ValueError, KeyError, TypeError):
            raise denied from None
    user = db.get(User, grant["owner"]) if grant["owner"] else None
    if user is None:
        if db.query(User).first():
            raise denied
        user = User(username="local-owner", password_hash=hash_password(secrets.token_urlsafe(32)))
        db.add(user)
        db.flush()
    token = _create_session(db, user, commit=False)
    _write_audit(db, user_id=user.id, action="auth.bootstrap", result="ok", detail={})
    response = RedirectResponse("/dashboard", status_code=303, headers={"Cache-Control": "no-store"})
    _set_session_cookie(response, token)
    return response


# ── Routes ────────────────────────────────────────────────────────────────────

@router.post(
    "/setup",
    status_code=status.HTTP_201_CREATED,
    response_model=LoginResponse,
    dependencies=[Depends(csrf_required)],
)
def setup(
    body: SetupRequest,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
) -> LoginResponse:
    """
    Create the first user and open a session.
    Returns 409 SETUP_CLOSED if a user already exists.
    Only reachable from localhost (FastAPI binds to 127.0.0.1).
    """
    if settings.boot_id or db.query(User).count() > 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "SETUP_CLOSED",
                    "message": "Setup is closed; a user already exists."},
        )

    user = User(
        username=body.username,
        password_hash=hash_password(body.password),
        created_at=datetime.now(timezone.utc),
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    token = _create_session(db, user)
    _set_session_cookie(response, token)

    _write_audit(db, user_id=user.id, action="auth.login", result="ok",
                 detail={"via": "setup"})

    logger.info("First user created: %s", user.username)
    return LoginResponse(user=UserOut(id=user.id, username=user.username))


@router.post(
    "/login",
    status_code=status.HTTP_200_OK,
    response_model=LoginResponse,
    dependencies=[Depends(csrf_required)],
)
def login(
    body: LoginRequest,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
) -> LoginResponse:
    """
    Verify credentials and set the session cookie.
    Returns the same 401 INVALID_CREDENTIALS for unknown user and wrong password
    (no username enumeration).
    """
    if settings.boot_id:
        raise HTTPException(403, detail={"code": "LOCAL_SESSION_REQUIRED", "message": "Open StackPilot using its launcher."})
    LoginRateLimiter.check(body.username)

    user: User | None = (
        db.query(User).filter(User.username == body.username).first()
    )

    if user is None or not verify_password(body.password, user.password_hash):
        LoginRateLimiter.record_failure(body.username)
        _write_audit(
            db,
            user_id=user.id if user else None,
            action="auth.login",
            result="denied",
            detail={"username": body.username},
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "INVALID_CREDENTIALS",
                    "message": "Invalid username or password."},
        )

    LoginRateLimiter.clear(body.username)
    token = _create_session(db, user)
    _set_session_cookie(response, token)

    _write_audit(db, user_id=user.id, action="auth.login", result="ok",
                 detail={})

    return LoginResponse(user=UserOut(id=user.id, username=user.username))


@router.post(
    "/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(csrf_required)],
)
def logout(
    request: Request,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> None:
    """Revoke the current session. Clears the cookie."""
    from app.core.security import hash_token as _hash_token
    raw_token = request.cookies.get(COOKIE_NAME)
    if raw_token:
        token_hash = _hash_token(raw_token)
        session: UserSession | None = (
            db.query(UserSession)
            .filter(UserSession.token_hash == token_hash)
            .first()
        )
        if session:
            session.revoked_at = datetime.now(timezone.utc)
            db.commit()

    response.delete_cookie(key=COOKIE_NAME, path="/")


@router.get(
    "/me",
    response_model=MeResponse,
)
def me(
    current_user: Annotated[User, Depends(get_current_user)],
) -> MeResponse:
    """Return the authenticated user's id and username."""
    return MeResponse(id=current_user.id, username=current_user.username, local_session=bool(settings.boot_id))
