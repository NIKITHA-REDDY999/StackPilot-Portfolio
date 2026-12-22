"""
Unit tests for authentication endpoints — Phase 1 exit criteria.

Covered:
  setup:   creates first user, sets cookie, closes after first user
  login:   correct credentials succeed; wrong credentials fail (same 401 always)
  logout:  revokes session; subsequent /me returns 401
  me:      returns user when authenticated; 401 when not
  CSRF:    all POST routes without header return 403
  session: expired/revoked sessions return 401
  rate:    10+ failures on a username trigger 429
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.security import hash_password, hash_token, session_expires_at
from app.db.models import User, UserSession

# ── Constants ─────────────────────────────────────────────────────────────────

CSRF = {"X-StackPilot-Request": "1"}
SETUP_URL = "/api/v1/auth/setup"
LOGIN_URL = "/api/v1/auth/login"
LOGOUT_URL = "/api/v1/auth/logout"
ME_URL = "/api/v1/auth/me"


def test_setup_and_login_parse_serialized_json(client: TestClient) -> None:
    body = json.dumps({"username": "fixture-user", "password": "fixture-password"})
    headers = {**CSRF, "Content-Type": "application/json"}
    assert client.post(SETUP_URL, content=body, headers=headers).status_code == 201
    client.cookies.clear()
    assert client.post(LOGIN_URL, content=body, headers=headers).status_code == 200
    assert client.get(ME_URL).status_code == 200


@pytest.mark.parametrize("url", [SETUP_URL, LOGIN_URL])
@pytest.mark.parametrize("case", ["wrong_content_type", "malformed_json", "invalid_password"])
def test_auth_validation_redacts_request_data(client: TestClient, url: str, case: str) -> None:
    marker = "fixture-password"
    body = json.dumps({"username": "fixture-user", "password": marker})
    content_type = "application/json"
    if case == "wrong_content_type":
        content_type = "text/plain;charset=UTF-8"
    elif case == "malformed_json":
        body = body[:-1]
    else:
        body = json.dumps({"username": "fixture-user", "password": [marker]})

    response = client.post(url, content=body, headers={**CSRF, "Content-Type": content_type})

    assert response.status_code == 422
    assert marker not in response.text
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    field, = error["fields"]
    assert set(field) == {"type", "loc", "msg"}
    assert field["type"] == {
        "wrong_content_type": "model_attributes_type",
        "malformed_json": "json_invalid",
        "invalid_password": "string_type",
    }[case]


# ── Helpers ───────────────────────────────────────────────────────────────────

def _seed_user(db: Session, username: str = "alice", password: str = "securepassword123") -> User:
    user = User(
        username=username,
        password_hash=hash_password(password),
        created_at=datetime.now(timezone.utc),
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _login(client: TestClient, username: str = "alice", password: str = "securepassword123"):
    return client.post(LOGIN_URL, json={"username": username, "password": password}, headers=CSRF)


# ── Setup endpoint ────────────────────────────────────────────────────────────

class TestSetup:
    def test_setup_creates_first_user(self, client: TestClient) -> None:
        resp = client.post(SETUP_URL, json={"username": "admin", "password": "adminpassword1"}, headers=CSRF)
        assert resp.status_code == 201
        data = resp.json()
        assert data["user"]["username"] == "admin"
        assert "id" in data["user"]

    def test_setup_sets_cookie(self, client: TestClient) -> None:
        resp = client.post(SETUP_URL, json={"username": "admin", "password": "adminpassword1"}, headers=CSRF)
        assert resp.status_code == 201
        assert "stackpilot_session" in resp.cookies

    def test_setup_closes_after_first_user(self, client: TestClient, db_session: Session) -> None:
        _seed_user(db_session)
        resp = client.post(SETUP_URL, json={"username": "other", "password": "anotherpassword1"}, headers=CSRF)
        assert resp.status_code == 409
        assert resp.json()["error"]["code"] == "SETUP_CLOSED"

    def test_setup_requires_csrf_header(self, client: TestClient) -> None:
        resp = client.post(SETUP_URL, json={"username": "admin", "password": "adminpassword1"})
        assert resp.status_code == 403
        assert resp.json()["error"]["code"] == "CSRF_HEADER_MISSING"

    def test_setup_rejects_short_password(self, client: TestClient) -> None:
        resp = client.post(SETUP_URL, json={"username": "admin", "password": "short"}, headers=CSRF)
        assert resp.status_code == 422

    def test_setup_normalises_username_to_lowercase(self, client: TestClient) -> None:
        resp = client.post(SETUP_URL, json={"username": "Admin", "password": "adminpassword1"}, headers=CSRF)
        assert resp.status_code == 201
        assert resp.json()["user"]["username"] == "admin"


# ── Login endpoint ────────────────────────────────────────────────────────────

class TestLogin:
    def test_login_success(self, client: TestClient, db_session: Session) -> None:
        _seed_user(db_session)
        resp = _login(client)
        assert resp.status_code == 200
        assert resp.json()["user"]["username"] == "alice"
        assert "stackpilot_session" in resp.cookies

    def test_login_wrong_password(self, client: TestClient, db_session: Session) -> None:
        _seed_user(db_session)
        resp = client.post(LOGIN_URL, json={"username": "alice", "password": "wrongpassword"}, headers=CSRF)
        assert resp.status_code == 401
        assert resp.json()["error"]["code"] == "INVALID_CREDENTIALS"

    def test_login_unknown_user(self, client: TestClient) -> None:
        resp = client.post(LOGIN_URL, json={"username": "ghost", "password": "doesnotmatter"}, headers=CSRF)
        assert resp.status_code == 401
        # Same error code as wrong password — no username enumeration.
        assert resp.json()["error"]["code"] == "INVALID_CREDENTIALS"

    def test_login_requires_csrf(self, client: TestClient, db_session: Session) -> None:
        _seed_user(db_session)
        resp = client.post(LOGIN_URL, json={"username": "alice", "password": "securepassword123"})
        assert resp.status_code == 403

    def test_login_rate_limit(self, client: TestClient) -> None:
        """11 failed attempts on the same username must yield 429 on the 11th."""
        for i in range(10):
            resp = client.post(LOGIN_URL, json={"username": "ratelimituser", "password": "wrong"}, headers=CSRF)
            assert resp.status_code == 401
        resp = client.post(LOGIN_URL, json={"username": "ratelimituser", "password": "wrong"}, headers=CSRF)
        assert resp.status_code == 429
        assert resp.json()["error"]["code"] == "LOGIN_RATE_LIMITED"


# ── Logout endpoint ───────────────────────────────────────────────────────────

class TestLogout:
    def test_logout_revokes_session(self, client: TestClient, db_session: Session) -> None:
        _seed_user(db_session)
        _login(client)  # sets cookie on client
        resp = client.post(LOGOUT_URL, headers=CSRF)
        assert resp.status_code == 204
        # Session is revoked — /me should now 401.
        me_resp = client.get(ME_URL)
        assert me_resp.status_code == 401

    def test_logout_requires_auth(self, client: TestClient) -> None:
        resp = client.post(LOGOUT_URL, headers=CSRF)
        assert resp.status_code == 401

    def test_logout_requires_csrf(self, client: TestClient, db_session: Session) -> None:
        _seed_user(db_session)
        _login(client)
        resp = client.post(LOGOUT_URL)  # no CSRF header
        assert resp.status_code == 403


# ── Me endpoint ───────────────────────────────────────────────────────────────

class TestMe:
    def test_me_authenticated(self, client: TestClient, db_session: Session) -> None:
        _seed_user(db_session)
        _login(client)
        resp = client.get(ME_URL)
        assert resp.status_code == 200
        assert resp.json()["username"] == "alice"

    def test_me_unauthenticated(self, client: TestClient) -> None:
        resp = client.get(ME_URL)
        assert resp.status_code == 401
        assert resp.json()["error"]["code"] == "UNAUTHENTICATED"

    def test_me_expired_session(self, client: TestClient, db_session: Session) -> None:
        """An expired session token must be rejected."""
        user = _seed_user(db_session)
        # Directly insert an already-expired session.
        expired_token = "expired_test_token_value_abc123"
        past = datetime.now(timezone.utc) - timedelta(hours=1)
        session = UserSession(
            user_id=user.id,
            token_hash=hash_token(expired_token),
            expires_at=past,
            created_at=past,
        )
        db_session.add(session)
        db_session.commit()
        # Send the expired token manually.
        resp = client.get(ME_URL, cookies={"stackpilot_session": expired_token})
        assert resp.status_code == 401
