"""Exercise login using Alembic and the production database dependency."""

from pathlib import Path
import sqlite3
from uuid import uuid4

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text

from app.config import settings
from app.core.security import hash_password
from app.db import session
from app.main import create_app


@pytest.mark.parametrize("first_revision", ["head", "0001", "0003"])
def test_login_on_fresh_and_upgraded_databases(tmp_path, monkeypatch, first_revision):
    backend = Path(__file__).resolve().parents[2]
    config = Config(str(backend / "alembic.ini"))
    config.set_main_option("script_location", str(backend / "alembic"))
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(session, "_engine", None)
    monkeypatch.setattr(session, "_SessionFactory", None)

    command.upgrade(config, first_revision)
    csrf = {"X-StackPilot-Request": "1"}
    credentials = {"username": "migration-fixture", "password": "test-fixture-password"}
    try:
        if first_revision == "head":
            with TestClient(create_app()) as client:
                setup = client.post("/api/v1/auth/setup", json=credentials, headers=csrf)
                assert setup.status_code == 201
                user = setup.json()["user"]
        else:
            user = {"id": uuid4().hex, "username": credentials["username"]}
            with sqlite3.connect(settings.db_path) as db:
                db.execute("INSERT INTO users (id, username, password_hash, created_at) VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
                           (user["id"], user["username"], hash_password(credentials["password"])))
                db.execute("INSERT INTO audit_events (id, user_id, action, result, detail_json, created_at) "
                           "VALUES (?, ?, 'auth.login', 'ok', '{}', CURRENT_TIMESTAMP)", (uuid4().hex, user["id"]))
            command.upgrade(config, "head")

        with TestClient(create_app()) as client:
            login = client.post("/api/v1/auth/login", json=credentials, headers=csrf)
            assert login.status_code == 200
            assert login.json()["user"] == user
            assert "HttpOnly" in login.headers.get("set-cookie", "")
            assert client.get("/api/v1/auth/me").json()["id"] == user["id"]
            assert client.post("/api/v1/auth/logout", headers=csrf).status_code == 204
            assert client.get("/api/v1/auth/me").status_code == 401

        with session._engine.connect() as conn:
            assert conn.scalar(text("SELECT version_num FROM alembic_version")) == "0007"
            assert conn.scalar(text("SELECT count(*) FROM sessions WHERE revoked_at IS NOT NULL")) == 1
            assert conn.scalar(text("SELECT count(*) FROM audit_events WHERE action='auth.login' AND result='ok'")) == 2
    finally:
        if session._engine is not None:
            session._engine.dispose()
