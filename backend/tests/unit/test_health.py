"""
Unit tests for GET /api/v1/health

Covered cases (Phase 1 — from the roadmap exit criteria):
  1. Health returns 200 with correct JSON shape.
  2. database is "ok" and api is "ok".
  3. setup_required is True when no users exist (empty DB).
  4. setup_required is False when at least one user exists.
  5. container_runtime is "unavailable" (Phase 3 adds DockerRuntime).
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.db.models import User


# ── Helpers ───────────────────────────────────────────────────────────────────

def _create_user(db: Session, username: str = "testuser") -> User:
    user = User(
        username=username.lower(),
        password_hash="$2b$12$placeholder_hash_not_real",
        created_at=datetime.now(timezone.utc),
    )
    db.add(user)
    db.commit()
    return user


# ── Tests ─────────────────────────────────────────────────────────────────────

class TestHealth:
    def test_health_returns_200(self, client: TestClient) -> None:
        response = client.get("/api/v1/health")
        assert response.status_code == 200

    def test_health_shape(self, client: TestClient) -> None:
        """Response must contain the four documented keys."""
        data = client.get("/api/v1/health").json()
        assert set(data.keys()) == {"api", "database", "container_runtime", "setup_required"}

    def test_api_is_ok(self, client: TestClient) -> None:
        data = client.get("/api/v1/health").json()
        assert data["api"] == "ok"

    def test_database_is_ok(self, client: TestClient) -> None:
        """The test DB (temp SQLite) should be reachable."""
        data = client.get("/api/v1/health").json()
        assert data["database"] == "ok"

    def test_setup_required_when_no_users(self, client: TestClient) -> None:
        """Empty database → first-run wizard must be triggered."""
        data = client.get("/api/v1/health").json()
        assert data["setup_required"] is True

    def test_setup_required_false_when_user_exists(
        self, client: TestClient, db_session: Session
    ) -> None:
        """Once a user exists, setup is closed."""
        _create_user(db_session)
        data = client.get("/api/v1/health").json()
        assert data["setup_required"] is False

    def test_container_runtime_unavailable_in_phase1(self, client: TestClient) -> None:
        """
        DockerRuntime is a Phase 3 addition.
        Until then the runtime is always 'unavailable'.
        """
        data = client.get("/api/v1/health").json()
        assert data["container_runtime"] == "unavailable"

    def test_health_requires_no_authentication(self, client: TestClient) -> None:
        """Health must be reachable without a session cookie."""
        # No auth headers sent — must still return 200.
        response = client.get("/api/v1/health")
        assert response.status_code == 200
