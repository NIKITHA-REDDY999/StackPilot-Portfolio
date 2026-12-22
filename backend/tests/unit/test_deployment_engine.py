import logging
import sqlite3

import pytest
from alembic import command
from alembic.config import Config
from pathlib import Path

from app.config import settings
from app.main import UTCFormatter
from app.services.deployment_context import ContextError, prepare, tar_context
from app.services.local_docker import DockerError, LocalDocker, clean_log


PLAN = {
    "language": "Python", "framework": "FastAPI", "runtime_requirement": ">=3.12",
    "container_port": 8000, "install_command": ["python", "-m", "pip", "install", "-r", "requirements.txt"],
    "start_command": ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"],
}


def test_review_digest_covers_uploaded_bytes_and_excludes_secret_files(tmp_path):
    (tmp_path / "requirements.txt").write_text("fastapi\nuvicorn\n")
    (tmp_path / "main.py").write_text("source")
    (tmp_path / ".env").write_text("PASSWORD=fixture-marker")
    (tmp_path / ".npmrc").write_text("_authToken=fixture-marker")
    (tmp_path / "Dockerfile").write_text("user instruction")
    assets = tmp_path / "public"
    assets.mkdir()
    (assets / "favicon.ico").write_bytes(b"first")
    entries, digest = prepare(tmp_path, PLAN)
    assert ".env" not in entries and ".npmrc" not in entries
    assert b"fixture-marker" not in tar_context(entries, "1" * 32)
    assert b"user instruction" not in entries["Dockerfile"]
    assert b"memory.swap.max" in entries["Dockerfile"]
    (assets / "favicon.ico").write_bytes(b"changed")
    assert prepare(tmp_path, PLAN)[1] != digest
    (tmp_path / "requirements.txt").write_text("x @ https://user:secret@example.invalid/x")
    with pytest.raises(ContextError, match="SENSITIVE_PROJECT_CONTENT"):
        prepare(tmp_path, PLAN)


def test_docker_controls_reject_foreign_container(monkeypatch):
    docker = LocalDocker("1" * 32)
    monkeypatch.setattr(docker, "_owned", lambda kind: ["a" * 64])
    monkeypatch.setattr(docker, "run", lambda *args: pytest.fail("unexpected daemon mutation"))
    with pytest.raises(DockerError, match="DOCKER_RESOURCE_MISSING"):
        docker.control("stop", "b" * 64)


@pytest.mark.parametrize("owned, matches, recovers", [(True, True, True), (False, True, False), (True, False, False)])
def test_timed_out_network_creation_requires_exact_owned_bridge(monkeypatch, owned, matches, recovers):
    docker = LocalDocker("1" * 32)

    def timeout(*args, **kwargs):
        assert kwargs["timeout"] == 60
        raise DockerError("DOCKER_TIMEOUT")

    monkeypatch.setattr(docker, "run", timeout)
    monkeypatch.setattr(docker, "_owned", lambda kind: ["a" * 64] if owned else [])
    name = docker.build_network if matches else docker.network
    monkeypatch.setattr(docker, "_metadata", lambda *args: f"{name} bridge")
    if recovers:
        docker.create_network(docker.build_network)
    else:
        with pytest.raises(DockerError, match="DOCKER_TIMEOUT"):
            docker.create_network(docker.build_network)


@pytest.mark.parametrize("line", [
    "PASSWORD=fixture-marker",
    '"api_key": "fixture-marker with spaces"',
    'DATABASE_PASSWORD="fixture-marker with spaces',
    "https://user:fixture-marker@example.invalid/",
    "postgresql://user:fixture-marker@localhost/db",
    "Authorization: Basic fixture-marker",
    "authorization: bearer fixture-marker",
    "Cookie: stackpilot_session=fixture-marker; another=fixture-marker",
    "Set-Cookie: stackpilot_session=fixture-marker; HttpOnly",
    "-----BEGIN OPENSSH PRIVATE KEY-----\nfixture-marker",
    "\x1b[31mPAS\x1b[0mSWORD=fixture-marker",
])
def test_log_redaction(line):
    output = clean_log(f"ordinary application event\n{line}")
    assert "fixture-marker" not in output
    assert output.startswith("ordinary application event\n")
    assert "[redacted]" in output


def test_launcher_log_timestamp_is_utc():
    record = logging.LogRecord("fixture", logging.INFO, __file__, 0, "fixture", (), None)
    record.created = 0
    formatter = UTCFormatter("%(asctime)s %(message)s", "%Y-%m-%dT%H:%M:%SZ")
    assert formatter.format(record) == "1970-01-01T00:00:00Z fixture"


def test_deployment_migration_preserves_existing_database(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    base = Path(__file__).resolve().parents[2]
    config = Config(str(base / "alembic.ini"))
    config.set_main_option("script_location", str(base / "alembic"))
    command.upgrade(config, "0002")
    with sqlite3.connect(settings.db_path) as db:
        db.execute("INSERT INTO users (id, username, password_hash, created_at) VALUES ('test-id', 'fixture', 'test-placeholder', CURRENT_TIMESTAMP)")
    command.upgrade(config, "head")
    with sqlite3.connect(settings.db_path) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == ("0007",)
        assert db.execute("SELECT id, password_hash FROM users").fetchone() == ("test-id", "test-placeholder")
        assert db.execute("SELECT count(*) FROM deployments").fetchone() == (0,)


def test_observability_migrations_preserve_project_and_deployment_ownership(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    base = Path(__file__).resolve().parents[2]
    config = Config(str(base / "alembic.ini"))
    config.set_main_option("script_location", str(base / "alembic"))
    command.upgrade(config, "0003")
    with sqlite3.connect(settings.db_path) as db:
        db.execute("PRAGMA foreign_keys = ON")
        db.executescript("""
            INSERT INTO users (id, username, password_hash, created_at) VALUES ('owner', 'fixture', 'placeholder', CURRENT_TIMESTAMP);
            INSERT INTO allowed_roots (id, owner_id, canonical_path, created_at) VALUES ('root','owner','fixture',CURRENT_TIMESTAMP);
            INSERT INTO projects (id, owner_id, root_id, name, source_path, created_at, updated_at)
                VALUES ('project','owner','root','fixture','fixture/app',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP);
            INSERT INTO analyses (id, project_id, created_at, report, fingerprint)
                VALUES ('analysis','project',CURRENT_TIMESTAMP,'{}','fixture-fingerprint');
            INSERT INTO deployment_plans (id, project_id, analysis_id, version, status, plan_hash, plan_json, created_at)
                VALUES ('plan','project','analysis',1,'ready','fixture-hash','{}',CURRENT_TIMESTAMP);
            INSERT INTO deployments (id, project_id, plan_id, status, progress, app_port, cleanup_pending, build_log, created_at, updated_at)
                VALUES ('deployment','project','plan','stopped',100,8000,0,'fixture',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP);
        """)
    command.upgrade(config, "head")
    with sqlite3.connect(settings.db_path) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == ("0007",)
        assert db.execute("SELECT owner_id, source_path FROM projects").fetchone() == ("owner", "fixture/app")
        assert db.execute("SELECT project_id, plan_id, status, progress FROM deployments").fetchone() == ("project", "plan", "stopped", 100)
        assert db.execute("SELECT public_requested FROM deployments").fetchone() == (None,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
