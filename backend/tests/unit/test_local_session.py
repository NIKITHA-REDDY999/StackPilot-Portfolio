import json
from pathlib import Path
import re
import sqlite3
import sys
import time

import pytest

from app.config import settings
from app.core.security import hash_token
from app.db.deployments import Deployment
from app.db.models import User
from app.db.projects import AllowedRoot, Analysis, Plan, Project
import launcher


def test_worker_exits_when_supervisor_loses_last_job_handle(tmp_path):
    import ctypes
    import os

    job = launcher.checked(launcher.create_job(None, None))
    try:
        limit = launcher.ExtendedLimits()
        limit.basic.flags = 0x2000
        launcher.checked(launcher.set_job(job, 9, ctypes.byref(limit), ctypes.sizeof(limit)))
        command = [sys.executable, "-c",
                   "import pathlib,socket,time; s=socket.socket(); s.bind(('127.0.0.1',0)); "
                   "s.listen(); pathlib.Path('ready').write_text(str(s.getsockname()[1])); time.sleep(6)"]
        process = launcher.child(job, command, tmp_path, "probe", tmp_path, dict(os.environ))
        deadline = time.monotonic() + 10
        while not (tmp_path / "ready").exists() or not (tmp_path / "ready").stat().st_size:
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(.05)
    finally:
        launcher.close(job)  # Simulate closing the Start window without running Stop.
    try:
        process.wait(timeout=2)
        launcher.require_free_port(int((tmp_path / "ready").read_text()))
    finally:
        process.wait(timeout=10)


def test_stop_without_supervisor_detects_listener_and_leaves_it_alive(tmp_path, monkeypatch, capsys):
    import socket
    import uuid

    monkeypatch.setattr(launcher, "MUTEX", "Local\\StackPilot-test-" + uuid.uuid4().hex)
    monkeypatch.setattr(launcher, "complete_public_shutdown", lambda: None)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        launcher.remember_shutdown_db(tmp_path / "stackpilot.db", (port, launcher.available_port(0)))
        monkeypatch.setenv("STACKPILOT_API_PORT", "invalid-in-stop-shell")
        with pytest.raises(RuntimeError, match=str(port)):
            launcher.stop()
        assert "StackPilot stopped." not in capsys.readouterr().out
        with socket.create_connection(listener.getsockname(), timeout=1):
            pass


@pytest.mark.parametrize("ipv6", [False, True])
def test_stop_checks_windows_listeners_when_exclusive_bind_fails(ipv6, monkeypatch):
    import socket

    if ipv6 and not socket.has_ipv6:
        pytest.skip("No IPv6 loopback")

    def unavailable(*args, **kwargs):
        raise RuntimeError("exclusive bind unavailable")

    monkeypatch.setattr(launcher, "require_free_port", unavailable)
    with socket.socket(socket.AF_INET6 if ipv6 else socket.AF_INET) as listener:
        listener.bind(("::1" if ipv6 else "127.0.0.1", 0))
        port = listener.getsockname()[1]
        ports = (launcher.available_port(0), port)
        launcher.verify_ports_released(ports)  # Reserved but not listening.
        listener.listen()
        with pytest.raises(RuntimeError, match=str(port)):
            launcher.verify_ports_released(ports)
    launcher.verify_ports_released(ports)


def test_two_launchers_cannot_own_the_same_data_directory(tmp_path):
    with launcher.lock_data_directory(tmp_path):
        with pytest.raises(RuntimeError, match="Another StackPilot launcher"):
            launcher.lock_data_directory(tmp_path)
    with launcher.lock_data_directory(tmp_path):
        pass


def test_bootstrap_write_failure_leaves_the_running_launcher_able_to_retry(tmp_path, monkeypatch):
    launcher_origin = "http://localhost:3000"
    boot = "a" * 32
    replace = Path.replace

    def fail_manifest(source, target):
        if target.suffix == ".json":
            raise PermissionError("disposable write interruption")
        return replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_manifest)
        with pytest.raises(PermissionError):
            launcher.bootstrap_files(tmp_path, boot, launcher_origin, "fixture")
    assert not (tmp_path / f".bootstrap-{boot}.json").exists()
    assert not list(tmp_path.glob("*.pending"))
    manifest, page, _ = launcher.bootstrap_files(tmp_path, boot, launcher_origin, "fixture")
    grant = re.search(r'name="grant" value="([^"]+)"', page.read_text(encoding="utf-8"))[1]
    assert json.loads(manifest.read_text(encoding="utf-8"))["digest"] == hash_token(grant)


def test_local_grant_origin_host_expiry_replay_and_restart(client, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "launcher", True)
    monkeypatch.setattr(settings, "public_origin", "http://localhost:3000")
    monkeypatch.setattr(settings, "boot_id", "a" * 32)
    path = "/api/v1/auth/bootstrap"
    headers = {"Host": "localhost:3000", "Origin": "null", "Content-Type": "application/x-www-form-urlencoded"}
    token = "z" * 43
    body = f"grant={token}"
    manifest = tmp_path / f".bootstrap-{settings.boot_id}.json"

    def prepare(expires):
        manifest.write_text(json.dumps({"digest": hash_token(token), "expires": expires, "owner": None}))

    prepare(time.time() - 1)
    assert client.post(path, headers=headers, content=body).status_code == 403
    prepare(time.time() + 90)
    assert client.post(path, headers={**headers, "Origin": "https://example.invalid"}, content=body).status_code == 403
    assert client.post(path, headers={**headers, "Host": "example.invalid"}, content=body).status_code == 400
    assert client.get("/api/v1/auth/me", headers={"Host": "localhost:3000"}).status_code == 401
    response = client.post(path, headers=headers, content=body, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/dashboard"
    assert response.headers["cache-control"] == "no-store"
    assert "Secure" in response.headers["set-cookie"] and "HttpOnly" in response.headers["set-cookie"]
    cookie = response.headers["set-cookie"].split(";", 1)[0]
    assert not manifest.exists()
    assert client.post(path, headers=headers, content=body).status_code == 403
    document = {**headers, "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
    replay = client.post(path, headers=document, content=body, follow_redirects=False)
    assert replay.status_code == 303 and replay.headers["location"] == "/"
    assert "set-cookie" not in replay.headers and replay.headers["cache-control"] == "no-store"
    assert client.post(path, headers={**document, "Origin": "https://example.invalid"},
                       content=body, follow_redirects=False).status_code == 403
    authenticated = {"Host": "localhost:3000", "Cookie": cookie}
    assert client.get("/api/v1/auth/me", headers=authenticated).json()["local_session"] is True
    assert client.post("/api/v1/notifications/read", headers=authenticated).status_code == 403
    monkeypatch.setattr(settings, "boot_id", "b" * 32)
    assert client.get("/api/v1/auth/me", headers=authenticated).status_code == 401


def test_local_grant_preserves_multiple_accounts_and_authenticates_selected_owner(client, db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "boot_id", "c" * 32)
    db_session.add_all([User(id=name, username=name, password_hash="disposable-unused-hash") for name in ("first", "second")])
    db_session.commit()
    token = "y" * 43
    manifest = tmp_path / f".bootstrap-{settings.boot_id}.json"
    manifest.write_text(json.dumps({"digest": hash_token(token), "expires": time.time() + 90, "owner": "second"}))
    response = client.post("/api/v1/auth/bootstrap", headers={"Origin": "null"}, data={"grant": token}, follow_redirects=False)
    assert response.status_code == 303
    cookie = response.headers["set-cookie"].split(";", 1)[0]
    assert client.get("/api/v1/auth/me", headers={"Cookie": cookie}).json()["id"] == "second"
    assert {row.id for row in db_session.query(User).all()} == {"first", "second"}


def test_local_session_preserves_existing_projects_and_deployment_history(client, db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "boot_id", "d" * 32)
    source = tmp_path / "existing-app"
    source.mkdir()
    user = User(id="existing-owner", username="existing-owner", password_hash="unused")
    db_session.add(user)
    db_session.flush()
    root = AllowedRoot(id="root-existing", owner_id=user.id, canonical_path=str(tmp_path))
    db_session.add(root)
    db_session.flush()
    project = Project(id="proj-existing", owner_id=user.id, root_id=root.id, name="existing-app", source_path=str(source))
    db_session.add(project)
    db_session.flush()
    analysis = Analysis(id="ana-existing", project_id=project.id,
                        report={"language": "Node.js", "framework": "Express", "score": 90}, fingerprint="fp-existing")
    db_session.add(analysis)
    db_session.flush()
    plan = Plan(id="plan-existing", project_id=project.id, analysis_id=analysis.id, version=1, status="ready",
                plan_hash="h" * 64, plan_json={"container_port": 3000, "deployment_context_hash": "c" * 64})
    db_session.add(plan)
    db_session.flush()
    deployment_id = "e" * 32
    deployment = Deployment(
        id=deployment_id, project_id=project.id, plan_id=plan.id, status="stopped", progress=100,
        app_port=3000, image_id="sha256:" + "1" * 64,
    )
    db_session.add(deployment)
    db_session.commit()

    token = "x" * 43
    manifest = tmp_path / f".bootstrap-{settings.boot_id}.json"
    manifest.write_text(json.dumps({"digest": hash_token(token), "expires": time.time() + 90, "owner": user.id}))
    response = client.post("/api/v1/auth/bootstrap", headers={"Origin": "null"}, data={"grant": token}, follow_redirects=False)
    assert response.status_code == 303
    cookie = response.headers["set-cookie"].split(";", 1)[0]
    headers = {"Cookie": cookie}

    projects = client.get("/api/v1/projects", headers=headers)
    assert projects.status_code == 200 and [p["id"] for p in projects.json()] == [project.id]
    deployments = client.get("/api/v1/deployments", headers=headers)
    assert deployments.status_code == 200 and [d["id"] for d in deployments.json()] == [deployment_id]
    history = client.get(f"/api/v1/deployments/{deployment_id}/history", headers=headers)
    assert history.status_code == 200 and history.json()[0]["plan_version"] == 1
    assert history.json()[0]["image_id"] == "sha256:" + "1" * 64


def test_launcher_choose_owner_selects_account_without_merging(tmp_path, monkeypatch):
    db_path = tmp_path / "multi-owner.db"
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE users (id TEXT PRIMARY KEY, username TEXT NOT NULL)")
        db.executemany("INSERT INTO users (id, username) VALUES (?, ?)", [("u1", "alice"), ("u2", "bob")])

    monkeypatch.setattr("builtins.input", lambda _prompt: "2")
    assert launcher.choose_owner(db_path) == "u2"
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT id, username FROM users ORDER BY username").fetchall() == [("u1", "alice"), ("u2", "bob")]

    monkeypatch.setattr("builtins.input", lambda _prompt: "9")
    with pytest.raises(RuntimeError, match="existing local owner"):
        launcher.choose_owner(db_path)

