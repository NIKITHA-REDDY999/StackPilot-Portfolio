from http.server import BaseHTTPRequestHandler, HTTPServer
from datetime import timedelta
from hashlib import sha256
import json
from threading import Event, Thread
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app.db.deployments import Deployment
from app.db.models import AuditEvent, User
from app.db.monitoring import Incident, IncidentEvent, MetricSample, MonitoringConfig
from app.db.projects import AllowedRoot, Analysis, Approval, Plan, Project
from app.api import deployments as deployment_api
from app.api import monitoring as monitoring_api
from app.core.security import hash_password
from app.services import monitoring as monitoring_service
from app.services.local_docker import DockerError
from app.services.monitoring import (
    Collector,
    MonitorSettings,
    check_endpoint,
    findings,
    measured_stats,
    record_incidents,
)

CSRF = {"X-StackPilot-Request": "1"}


def _seed_deployment(db_session, tmp_path, *, status="running", error_code=None, build_log="", runtime_log=None):
    user = User(id="owner-1", username="owner", password_hash="unused")
    db_session.add(user)
    db_session.flush()
    root = AllowedRoot(id="root-1", owner_id=user.id, canonical_path=str(tmp_path))
    db_session.add(root)
    db_session.flush()
    project = Project(id="proj-1", owner_id=user.id, root_id=root.id, name="fixture-app", source_path=str(tmp_path))
    db_session.add(project)
    db_session.flush()
    analysis = Analysis(id="ana-1", project_id=project.id, report={}, fingerprint="fp-1")
    db_session.add(analysis)
    db_session.flush()
    plan = Plan(id="plan-1", project_id=project.id, analysis_id=analysis.id, version=1, status="ready",
                plan_hash="h" * 64, plan_json={"container_port": 3000})
    db_session.add(plan)
    db_session.flush()
    deployment = Deployment(
        id="d" * 32, project_id=project.id, plan_id=plan.id, status=status, app_port=3000,
        error_code=error_code, build_log=build_log, runtime_log=runtime_log,
    )
    db_session.add(deployment)
    db_session.commit()
    return deployment


def test_offline_diagnosis_uses_owned_records_without_echoing_logs(client, db_session, tmp_path, monkeypatch):
    deployment = _seed_deployment(db_session, tmp_path, status="failed", error_code="DOCKER_COMMAND_FAILED",
                                  build_log="No matching distribution found for disposable-secret-marker")
    db_session.get(User, "owner-1").password_hash = hash_password("test-fixture-password")
    db_session.add(User(id="other-owner", username="other-user", password_hash=hash_password("other-fixture-password")))
    db_session.commit()
    route = f"/api/v1/deployments/{deployment.id}/diagnosis"
    monkeypatch.setattr(monitoring_service.LocalDocker, "run", lambda *_: pytest.fail("Offline diagnosis requires no Docker call"))
    assert client.get(route).status_code == 401
    assert client.post("/api/v1/auth/login", headers=CSRF,
                       json={"username": "other-user", "password": "other-fixture-password"}).status_code == 200
    assert client.get(route).status_code == 404
    assert client.post("/api/v1/auth/login", headers=CSRF,
                       json={"username": "owner", "password": "test-fixture-password"}).status_code == 200

    response = client.get(route)
    assert response.status_code == 200
    report = response.json()
    assert report["mode"] == "offline"
    assert [item["category"] for item in report["diagnoses"]] == ["dependency"]
    assert report["diagnoses"][0]["confidence"] == "suspected"
    assert "disposable-secret-marker" not in response.text


def test_tunnel_revocation_is_owner_scoped_and_survives_a_docker_error(client, db_session, tmp_path, monkeypatch):
    deployment = _seed_deployment(db_session, tmp_path)
    deployment.public_requested = True
    db_session.get(User, "owner-1").password_hash = hash_password("test-fixture-password")
    db_session.add(User(id="other-owner", username="other-user", password_hash=hash_password("other-fixture-password")))
    db_session.commit()
    route = f"/api/v1/deployments/{deployment.id}/public-access/stop"

    def unavailable(_):
        raise DockerError("DOCKER_UNAVAILABLE")

    monkeypatch.setattr(deployment_api.public_tunnels, "suspend", unavailable)
    assert client.post(route, headers=CSRF).status_code == 401
    assert client.post("/api/v1/auth/login", headers=CSRF,
                       json={"username": "other-user", "password": "other-fixture-password"}).status_code == 200
    assert client.post(route, headers=CSRF).status_code == 404
    assert client.post("/api/v1/auth/login", headers=CSRF,
                       json={"username": "owner", "password": "test-fixture-password"}).status_code == 200
    assert client.post(route).status_code == 403
    assert client.post(route, headers=CSRF).status_code == 503
    db_session.refresh(deployment)
    assert deployment.public_requested is False and deployment.status == "running"


def test_archive_preserves_pending_public_revocation_if_docker_is_down(client, db_session, tmp_path, monkeypatch):
    deployment = _seed_deployment(db_session, tmp_path)
    deployment.public_requested = True
    db_session.get(User, "owner-1").password_hash = hash_password("test-fixture-password")
    db_session.commit()

    def unavailable(_):
        raise DockerError("DOCKER_UNAVAILABLE")

    monkeypatch.setattr(deployment_api.public_tunnels, "suspend", unavailable)
    assert client.post("/api/v1/auth/login", headers=CSRF,
                       json={"username": "owner", "password": "test-fixture-password"}).status_code == 200
    reply = client.post(f"/api/v1/projects/{deployment.project_id}/archive", headers=CSRF)
    assert reply.status_code == 503 and reply.json()["error"]["code"] == "PUBLIC_REVOCATION_PENDING"
    db_session.refresh(deployment)
    assert deployment.public_requested is False
    archived_at = db_session.get(Project, deployment.project_id).archived_at
    assert archived_at is not None

    attempts = []
    monkeypatch.setattr(deployment_api.public_tunnels, "suspend", lambda row: attempts.append(row.id))
    route = f"/api/v1/projects/{deployment.project_id}/archive"
    assert client.post(route, headers=CSRF).status_code == 204
    assert client.post(route, headers=CSRF).status_code == 204
    db_session.refresh(deployment)
    assert deployment.public_requested is None and attempts == [deployment.id]
    assert db_session.get(Project, deployment.project_id, populate_existing=True).archived_at == archived_at


@pytest.mark.parametrize(("log", "category"), [
    ("No space left on device", "disk"),
    ("address already in use", "port"),
    ("Could not import module 'main'", "entrypoint"),
    ("missing environment variable", "environment"),
    ("database connection refused", "database"),
    ("EACCES", "permission"),
    ("Temporary failure in name resolution", "network"),
])
def test_offline_diagnosis_recognizes_local_log_markers(log, category):
    deployment = SimpleNamespace(status="failed", error_code="DOCKER_COMMAND_FAILED", build_log=log, runtime_log=None)
    [issue] = monitoring_api.diagnose(deployment, [], MonitorSettings())
    assert issue.category == category
    assert issue.confidence == "suspected"


def test_offline_diagnosis_uses_measurements_and_suppresses_intentional_stops():
    measured = {"state": "running", "cpu_percent": 96, "memory_percent": 98}
    deployment = SimpleNamespace(status="running", error_code=None)
    issues = monitoring_api.diagnose(deployment, [measured] * 3, MonitorSettings())
    assert {issue.category for issue in issues} == {"cpu", "memory"}
    assert all("Three measurements" in issue.evidence for issue in issues)
    deployment.status = "stopping"
    assert monitoring_api.diagnose(deployment, [{"state": "exited", "exit_code": 143}], MonitorSettings()) == []


def test_offline_diagnosis_leaves_unexplained_failures_unknown():
    deployment = SimpleNamespace(status="failed", error_code="DEPLOYMENT_FAILED", build_log="GET /favicon.ico 404",
                                 runtime_log=None)
    [issue] = monitoring_api.diagnose(deployment, [], MonitorSettings())
    assert issue.category == "deployment" and issue.confidence == "unknown"


def test_real_docker_stat_formats_preserve_null_and_zero():
    data = measured_stats({"CPUPerc": "0.00%", "MemUsage": "32MiB / 512MiB", "NetIO": "12.5kB / 0B"})
    assert data["cpu_percent"] == 0
    assert data["memory_bytes"] == 32 * 1024 ** 2
    assert data["memory_percent"] == 6.25
    assert data["network_rx_bytes"] == 12500
    assert data["network_tx_bytes"] == 0
    assert data["disk_read_bytes"] is None
    stopped = measured_stats({"CPUPerc": "0.00%", "MemUsage": "0B / 0B", "NetIO": "0B / 0B"})
    assert all(value is None for value in stopped.values())


@pytest.mark.parametrize("path", ["//example.invalid", "http://127.0.0.1/", "/health\r\nLocation:"])
def test_health_settings_reject_nonlocal_request_targets(path):
    with pytest.raises(ValueError):
        MonitorSettings(path=path)


def test_incidents_use_sustained_samples_and_explicit_oom_flag():
    deployment = SimpleNamespace(status="running")
    cfg = MonitorSettings()
    running = {"state": "running", "docker_available": True, "cpu_percent": 90}
    inactive = {"state": "stopped", "docker_available": None}
    assert not findings(deployment, running, [running], cfg)
    assert "cpu" in findings(deployment, running, [running, running], cfg)
    assert not findings(deployment, inactive, [running, running], cfg)
    failure = {"state": "exited", "docker_available": True, "oom_killed": True}
    assert findings(deployment, failure, [], cfg)["oom"][1]["confidence"] == "confirmed"


def test_collector_skips_stopped_and_removed_deployments(db_engine, db_session, tmp_path, monkeypatch):
    user = User(id="owner-idle", username="idle", password_hash="unused")
    db_session.add(user)
    db_session.flush()
    root = AllowedRoot(id="root-idle", owner_id=user.id, canonical_path=str(tmp_path))
    db_session.add(root)
    db_session.flush()
    project = Project(id="proj-idle", owner_id=user.id, root_id=root.id, name="idle-app", source_path=str(tmp_path))
    db_session.add(project)
    db_session.flush()
    analysis = Analysis(id="ana-idle", project_id=project.id, report={}, fingerprint="fp-idle")
    db_session.add(analysis)
    db_session.flush()
    plan = Plan(id="plan-idle", project_id=project.id, analysis_id=analysis.id, version=1, status="ready",
                plan_hash="h" * 64, plan_json={"container_port": 3000})
    db_session.add(plan)
    db_session.flush()
    stopped = Deployment(id="a" * 32, project_id=project.id, plan_id=plan.id, status="stopped", app_port=3000)
    removed = Deployment(id="b" * 32, project_id=project.id, plan_id=plan.id, status="removed", app_port=3000)
    db_session.add_all([stopped, removed])
    db_session.commit()

    monkeypatch.setattr(monitoring_service, "snapshot", lambda *args: pytest.fail("should not sample stopped/removed"))
    Collector(sessionmaker(bind=db_engine)).collect()
    assert db_session.scalar(select(MetricSample)) is None


def test_repeated_restart_failures_detect_and_recover(db_session, tmp_path):
    deployment = _seed_deployment(db_session, tmp_path, status="running")
    cfg = MonitorSettings(failures=2)
    s1 = {"state": "running", "docker_available": True, "health": "healthy", "success_count": 1, "restart_count": 1}
    s2 = {"state": "running", "docker_available": True, "health": "healthy", "success_count": 2, "restart_count": 2}
    s3 = {"state": "running", "docker_available": True, "health": "healthy", "success_count": 3, "restart_count": 3}

    assert "restarts" not in findings(deployment, s2, [s1], cfg)
    record_incidents(db_session, deployment, s3, [s2, s1], cfg, 1000)
    db_session.commit()
    row = db_session.scalar(select(Incident).where(Incident.category == "restarts"))
    assert row is not None and row.state == "open" and row.severity == "error"
    assert row.diagnosis["confidence"] == "confirmed"

    # Not yet stable for 3 samples: stays open.
    record_incidents(db_session, deployment, s3, [s3, s2], cfg, 1010)
    db_session.commit()
    db_session.refresh(row)
    assert row.state == "open"

    # Stable across 3 consecutive samples: resolves.
    record_incidents(db_session, deployment, s3, [s3, s3], cfg, 1020)
    db_session.commit()
    db_session.refresh(row)
    assert row.state == "resolved" and row.resolved_at == 1020


@pytest.mark.parametrize("error_code,build_log,runtime_log,expected_cat,expected_conf", [
    ("DOCKER_COMMAND_FAILED", "ERROR: No matching distribution found for badpkg", "", "dependency", "confirmed"),
    ("DOCKER_COMMAND_FAILED", "npm error code ERESOLVE", "", "dependency", "confirmed"),
    ("DOCKER_BUILD_TIMEOUT", "step 1", "", "build-timeout", "confirmed"),
    ("DOCKER_PORT_CONFLICT", "", "", "port", "confirmed"),
    ("APP_START_TIMEOUT", "", "", "startup", "confirmed"),
    ("CONTAINER_EXITED", "", 'Error: Could not import module "missing"', "entrypoint", "probable"),
    ("DOCKER_COMMAND_FAILED", "generic failure", "generic output", "deployment", "probable"),
])
def test_failed_deployment_diagnostic_categories(error_code, build_log, runtime_log, expected_cat, expected_conf):
    deployment = SimpleNamespace(status="failed", error_code=error_code, build_log=build_log, runtime_log=runtime_log)
    result = findings(deployment, {}, [], MonitorSettings())
    assert list(result) == [expected_cat]
    assert result[expected_cat][1]["confidence"] == expected_conf


def test_collector_persists_failed_deployment_diagnostic_for_api(client, db_engine, db_session, tmp_path):
    _seed_deployment(db_session, tmp_path, status="failed", error_code="APP_START_TIMEOUT", build_log="built ok")
    Collector(sessionmaker(bind=db_engine)).collect()
    assert client.post("/api/v1/auth/setup", headers=CSRF,
                       json={"username": "owner", "password": "test-fixture-password"}).status_code == 409
    # Authenticate via UserSession directly or test via DB query + login
    from app.core.security import hash_password
    owner = db_session.get(User, "owner-1")
    owner.password_hash = hash_password("test-fixture-password")
    db_session.commit()
    assert client.post("/api/v1/auth/login", headers=CSRF,
                       json={"username": "owner", "password": "test-fixture-password"}).status_code == 200
    rows = client.get("/api/v1/incidents", params={"category": "startup"}).json()
    assert len(rows) == 1 and rows[0]["state"] == "open" and rows[0]["confidence"] == "confirmed"


def test_unsupported_claims_and_intentional_shutdown_suppressed():
    cfg = MonitorSettings()
    running = SimpleNamespace(status="running")
    high_once = {"state": "running", "docker_available": True, "memory_percent": 99, "response_ms": 4000, "oom_killed": False}
    assert not findings(running, high_once, [high_once], cfg)

    stopped = SimpleNamespace(status="stopped")
    exited_sample = {"state": "exited", "docker_available": True, "exit_code": 137, "checked": False, "health": "unhealthy"}
    assert not findings(stopped, exited_sample, [], cfg)


def test_stop_reports_busy_database_before_touching_docker(client, db_engine, db_session, tmp_path, monkeypatch):
    deployment = _seed_deployment(db_session, tmp_path)
    deployment.container_id = "a" * 64
    db_session.get(User, "owner-1").password_hash = hash_password("test-fixture-password")
    db_session.commit()
    route = f"/api/v1/deployments/{deployment.id}/actions/stop"
    assert client.post("/api/v1/auth/login", headers=CSRF,
                       json={"username": "owner", "password": "test-fixture-password"}).status_code == 200
    calls = []
    monkeypatch.setattr(deployment_api.LocalDocker, "control", lambda *args: calls.append(args[1]))

    @event.listens_for(db_engine, "checkout")
    def short_busy_timeout(connection, *_):
        connection.execute("PRAGMA busy_timeout=50")

    with db_engine.connect() as writer:
        writer.exec_driver_sql("BEGIN IMMEDIATE")
        response = client.post(route, headers=CSRF)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "DEPLOYMENT_DATABASE_BUSY"
    assert calls == []
    assert db_session.get(Deployment, deployment.id, populate_existing=True).status == "running"


@pytest.mark.parametrize("scenario", ["running", "late_docker_reply", "stale_stopped_record"])
def test_intentional_stop_recovers_and_can_be_repeated(client, db_engine, db_session, tmp_path, monkeypatch, scenario):
    deployment = _seed_deployment(db_session, tmp_path)
    deployment.container_id = "a" * 64
    deployment.host_port = 33000
    if scenario == "stale_stopped_record":
        deployment.status = "stopped"
    db_session.get(User, "owner-1").password_hash = hash_password("test-fixture-password")
    db_session.commit()
    identifier = deployment.id
    route = f"/api/v1/deployments/{identifier}"
    assert client.post("/api/v1/auth/login", headers=CSRF,
                       json={"username": "owner", "password": "test-fixture-password"}).status_code == 200
    calls = []
    docker_state = ("running", 33000)

    def control(_docker, action, _container):
        nonlocal docker_state
        calls.append(action)
        with sessionmaker(bind=db_engine)() as reader:
            assert reader.get(Deployment, identifier).status == "stopping"
        monkeypatch.setattr(monitoring_service, "snapshot", lambda *_: pytest.fail("sampled an intentional stop"))
        Collector(sessionmaker(bind=db_engine)).collect()
        if scenario == "late_docker_reply":
            raise DockerError("DOCKER_TIMEOUT")
        docker_state = ("exited", None)

    monkeypatch.setattr(deployment_api.LocalDocker, "control", control)
    monkeypatch.setattr(deployment_api.LocalDocker, "info", lambda *_: docker_state)
    response = client.post(route + "/actions/stop", headers=CSRF)
    if scenario == "late_docker_reply":
        assert response.status_code == 503
        assert client.get(route).json()["status"] == "stopping"
        docker_state = ("exited", None)
        Collector(sessionmaker(bind=db_engine)).collect()
    else:
        assert response.status_code == 200
    refreshed = client.get(route).json()
    assert refreshed["status"] == "stopped"
    assert refreshed["url"] is None and refreshed["host_port"] is None
    assert client.post(route + "/actions/stop", headers=CSRF).json()["status"] == "stopped"
    assert calls == ["stop"]
    assert client.get("/api/v1/incidents", params={"deployment_id": identifier}).json() == []
    completed = db_session.scalars(select(AuditEvent).where(
        AuditEvent.target_id == identifier, AuditEvent.action == "deployment.stop"
    )).all()
    assert len(completed) == 1 and completed[0].user_id == "owner-1"


def test_start_recovers_a_confirmed_stop_before_restart(client, db_session, tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path.with_name(tmp_path.name + "-sensitive")))
    deployment = _seed_deployment(db_session, tmp_path, status="stopping")
    deployment.container_id = "a" * 64
    db_session.get(User, "owner-1").password_hash = hash_password("test-fixture-password")
    db_session.commit()
    identifier = deployment.id
    route = f"/api/v1/deployments/{identifier}/actions/start"
    assert client.post("/api/v1/auth/login", headers=CSRF,
                       json={"username": "owner", "password": "test-fixture-password"}).status_code == 200
    calls = []
    monkeypatch.setattr(deployment_api.LocalDocker, "info", lambda *_: ("exited", None))
    monkeypatch.setattr(deployment_api.LocalDocker, "control", lambda _docker, action, _container: calls.append(action))
    monkeypatch.setattr(deployment_api, "wait_http", lambda *_: 33000)
    response = client.post(route, headers=CSRF)
    assert response.status_code == 200 and response.json()["status"] == "running"
    assert calls == ["start"]
    events = db_session.scalars(select(AuditEvent.action).where(AuditEvent.target_id == identifier)
                               .order_by(AuditEvent.created_at)).all()
    assert events == ["deployment.stop", "deployment.start"]


@pytest.mark.parametrize("redeploy", [False, True])
def test_pending_stop_blocks_another_deployment(client, db_session, tmp_path, monkeypatch, redeploy):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path.with_name(tmp_path.name + "-sensitive")))
    deployment = _seed_deployment(db_session, tmp_path, status="stopping")
    plan = db_session.get(Plan, deployment.plan_id)
    plan.plan_json = {"container_port": 3000, "deployment_context_hash": "fixture-context"}
    plan.plan_hash = sha256(deployment_api.canonical_json(plan.plan_json).encode()).hexdigest()
    db_session.add(Approval(plan_id=plan.id, user_id="owner-1", plan_hash=plan.plan_hash))
    older_id = "e" * 32
    if redeploy:
        db_session.add(Deployment(id=older_id, project_id=deployment.project_id, plan_id=plan.id,
                                  status="stopped", app_port=3000))
    db_session.get(User, "owner-1").password_hash = hash_password("test-fixture-password")
    db_session.commit()
    assert client.post("/api/v1/auth/login", headers=CSRF,
                       json={"username": "owner", "password": "test-fixture-password"}).status_code == 200
    monkeypatch.setattr(deployment_api, "prepare", lambda *_: ([], "fixture-context"))
    monkeypatch.setattr(deployment_api.LocalDocker, "check", lambda *_: pytest.fail("started a duplicate deployment"))
    route = f"/api/v1/deployments/{older_id}/redeploy" if redeploy else f"/api/v1/plans/{plan.id}/deploy"
    response = client.post(route, headers=CSRF, json={"plan_hash": plan.plan_hash})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "DEPLOYMENT_BUSY"


def test_collector_discards_sample_from_before_stop_start_cycle(db_engine, db_session, tmp_path, monkeypatch):
    deployment = _seed_deployment(db_session, tmp_path)
    identifier = deployment.id
    factory = sessionmaker(bind=db_engine)

    def stale_exit_sample(*_):
        with factory() as writer:
            current = writer.get(Deployment, identifier)
            current.status = "stopped"
            writer.commit()
            current.status = "running"
            writer.commit()
        return {"state": "exited", "exit_code": 143, "docker_available": True}

    monkeypatch.setattr(monitoring_service, "snapshot", stale_exit_sample)
    Collector(factory).collect()
    assert db_session.scalar(select(Incident).where(Incident.deployment_id == identifier)) is None
    assert db_session.scalar(select(MetricSample).where(MetricSample.deployment_id == identifier)) is None


def test_collector_confirms_pending_stop_without_a_page_request(db_engine, db_session, tmp_path, monkeypatch):
    deployment = _seed_deployment(db_session, tmp_path, status="stopping")
    deployment.container_id = "a" * 64
    db_session.commit()
    identifier = deployment.id
    monkeypatch.setattr(deployment_api.LocalDocker, "info", lambda *_: ("exited", None))
    monkeypatch.setattr(monitoring_service, "snapshot", lambda *_: pytest.fail("sampled a pending stop"))
    collector = Collector(sessionmaker(bind=db_engine), reconcile_stop=deployment_api.reconcile_pending_stop)
    collector.collect()
    collector.collect()
    assert db_session.get(Deployment, identifier, populate_existing=True).status == "stopped"
    assert db_session.scalar(select(Incident).where(Incident.deployment_id == identifier)) is None
    events = db_session.scalars(select(AuditEvent.action).where(AuditEvent.target_id == identifier)).all()
    assert events == ["deployment.stop"]


def test_collector_prevents_lifecycle_write_between_validation_and_incident(db_engine, db_session, tmp_path, monkeypatch):
    deployment = _seed_deployment(db_session, tmp_path)
    identifier = deployment.id
    monkeypatch.setattr(monitoring_service, "snapshot", lambda *_: {"state": "running"})
    validated = []

    def try_write(*_):
        with db_engine.connect() as writer:
            writer.exec_driver_sql("PRAGMA busy_timeout=20")
            try:
                with pytest.raises(OperationalError, match="database is locked"):
                    writer.exec_driver_sql("UPDATE deployments SET status='stopping' WHERE id=?", (identifier,))
            finally:
                writer.exec_driver_sql("PRAGMA busy_timeout=5000")
        validated.append(identifier)

    monkeypatch.setattr(monitoring_service, "record_incidents", try_write)
    Collector(sessionmaker(bind=db_engine)).collect()
    assert validated == [identifier]


def test_collector_excludes_health_history_from_before_start(db_engine, db_session, tmp_path, monkeypatch):
    deployment = _seed_deployment(db_session, tmp_path)
    db_session.add(MetricSample(deployment_id=deployment.id, sampled_at=int(time.time()) - 10,
                                data={"failure_count": 2, "health": "unhealthy"}))
    db_session.commit()
    assert monitoring_api.latest(db_session, deployment) is None

    def current_sample(_row, _config, previous):
        assert previous == {}
        return {"state": "running"}

    monkeypatch.setattr(monitoring_service, "snapshot", current_sample)
    Collector(sessionmaker(bind=db_engine)).collect()
    assert db_session.scalar(select(Incident).where(Incident.deployment_id == deployment.id)) is None


@pytest.mark.parametrize("action", ["stop", "remove", "rollback"])
def test_lifecycle_waits_for_an_existing_replacement_build(client, db_session, tmp_path, monkeypatch, action):
    deployment = _seed_deployment(db_session, tmp_path)
    deployment.container_id = "a" * 64
    replacement = Deployment(id="e" * 32, project_id=deployment.project_id, plan_id=deployment.plan_id,
                             replaces_id=deployment.id, status="building", app_port=3000)
    db_session.add(replacement)
    previous = Deployment(id="c" * 32, project_id=deployment.project_id, plan_id=deployment.plan_id,
                          status="stopped", app_port=3000)
    db_session.add(previous)
    db_session.get(User, "owner-1").password_hash = hash_password("test-fixture-password")
    db_session.commit()
    assert client.post("/api/v1/auth/login", headers=CSRF,
                       json={"username": "owner", "password": "test-fixture-password"}).status_code == 200
    monkeypatch.setattr(deployment_api.LocalDocker, "control", lambda *_: pytest.fail("stopped during replacement"))
    route = f"/api/v1/deployments/{deployment.id}"
    if action == "rollback":
        response = client.post(route + "/rollback", headers=CSRF, json={"target": previous.id, "confirmed": True})
    else:
        response = client.post(f"{route}/actions/{action}", headers=CSRF)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "REPLACEMENT_IN_PROGRESS"


@pytest.mark.parametrize("scenario", ["confirmed", "late_shutdown", "busy_confirmation", "removed", "ownership_changed"])
def test_ready_replacement_survives_uncertain_old_shutdown(client, db_engine, db_session, tmp_path, monkeypatch, scenario):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path.with_name(tmp_path.name + "-sensitive")))
    previous = _seed_deployment(db_session, tmp_path)
    previous.container_id = "a" * 64
    replacement = Deployment(id="e" * 32, project_id=previous.project_id, plan_id=previous.plan_id,
                             replaces_id=previous.id, status="queued", app_port=3000)
    db_session.add(replacement)
    db_session.get(User, "owner-1").password_hash = hash_password("test-fixture-password")
    db_session.commit()
    previous_id, replacement_id = previous.id, replacement.id
    factory = sessionmaker(bind=db_engine)
    stop_attempts = 0
    cleaned = []
    finish_stop = deployment_api.finish_stop

    def confirm_stop(db, row):
        if scenario == "busy_confirmation":
            deployment_api.fail(503, "DEPLOYMENT_DATABASE_BUSY", "Fixture database is busy.")
        finish_stop(db, row)

    def control(action, _container):
        nonlocal stop_attempts
        assert action == "stop"
        with factory() as reader:
            assert reader.get(Deployment, previous_id).status == "stopping"
            candidate = reader.get(Deployment, replacement_id)
            assert candidate.status == "running" and candidate.error_code == "PREVIOUS_CONTAINER_NOT_STOPPED"
        stop_attempts += 1
        raise DockerError("DOCKER_TIMEOUT")

    def info(*_):
        if scenario in {"removed", "ownership_changed"}:
            raise DockerError("DOCKER_RESOURCE_MISSING")
        needed = 2 if scenario == "late_shutdown" else 1
        return ("exited", None) if stop_attempts >= needed else ("running", 33000)

    old_docker = SimpleNamespace(control=control, info=info, container_exists=lambda _: scenario != "removed")
    new_docker = SimpleNamespace(build=lambda *_: "image", create=lambda *_: "container",
                                 control=lambda *_: None, logs=lambda *_: "", cleanup=lambda: cleaned.append(True))
    monkeypatch.setattr(deployment_api, "LocalDocker", lambda identifier: old_docker if identifier == previous_id else new_docker)
    monkeypatch.setattr(deployment_api, "wait_http", lambda *_, **__: 33001)
    monkeypatch.setattr(deployment_api, "finish_stop", confirm_stop)
    deployment_api.run_job(factory, replacement_id, b"fixture", Event())

    old_exited = scenario == "confirmed"
    current = db_session.get(Deployment, replacement_id, populate_existing=True)
    old = db_session.get(Deployment, previous_id, populate_existing=True)
    assert current.status == "running"
    assert cleaned == []
    assert current.cleanup_pending is False
    if scenario in {"removed", "ownership_changed"}:
        assert stop_attempts == 0
        if scenario == "removed":
            assert old.status == "failed" and old.container_id is None
            assert current.error_code is None
        else:
            assert old.status == "running" and old.container_id is not None
            assert current.error_code == "PREVIOUS_CONTAINER_NOT_STOPPED"
            with factory() as db:
                assert not deployment_api.reconcile(db, db.get(Deployment, previous_id))
            assert db_session.get(Deployment, previous_id, populate_existing=True).container_id == "a" * 64
            assert db_session.get(Deployment, replacement_id, populate_existing=True).error_code == "PREVIOUS_CONTAINER_NOT_STOPPED"
        return
    assert old.status == ("stopped" if old_exited else "stopping")
    assert current.error_code == (None if old_exited else "PREVIOUS_CONTAINER_NOT_STOPPED")
    if not old_exited:
        assert client.post("/api/v1/auth/login", headers=CSRF,
                           json={"username": "owner", "password": "test-fixture-password"}).status_code == 200
        restarted = client.post(f"/api/v1/deployments/{replacement_id}/actions/restart", headers=CSRF)
        assert restarted.status_code == 200
        assert restarted.json()["error_code"] == "PREVIOUS_CONTAINER_NOT_STOPPED"
        monkeypatch.setattr(deployment_api, "finish_stop", finish_stop)
        with factory() as db:
            deployment_api.reconcile_pending_stop(db, replacement_id)
        assert db_session.get(Deployment, previous_id, populate_existing=True).status == "stopped"
        assert db_session.get(Deployment, replacement_id, populate_existing=True).error_code is None
        assert cleaned == []


@pytest.mark.parametrize("persistent", [False, True])
def test_failed_public_candidate_cannot_replace_the_working_deployment(db_engine, db_session, tmp_path, monkeypatch, persistent):
    previous = _seed_deployment(db_session, tmp_path)
    previous.container_id = "a" * 64
    previous.public_requested = True
    if persistent:
        db_session.get(Plan, previous.plan_id).plan_json = {"language": "Python", "persistent_data_dir": "/stackpilot-data"}
    candidate = Deployment(id="e" * 32, project_id=previous.project_id, plan_id=previous.plan_id,
                           replaces_id=previous.id, status="queued", app_port=3000, public_requested=True)
    db_session.add(candidate)
    db_session.commit()
    events = []
    prior_state = "running"

    def previous_control(action, _):
        nonlocal prior_state
        events.append("old " + action)
        prior_state = "exited" if action == "stop" else "running"

    previous_docker = SimpleNamespace(info=lambda *_: (prior_state, 33000), control=previous_control)
    candidate_docker = SimpleNamespace(
        build=lambda *_: "image", create=lambda *args: events.append(("create", args[-1])) or "new-container",
        control=lambda *args: events.append("candidate start"), logs=lambda *_: "",
        cleanup=lambda: events.append("candidate remove"),
        copy_data=lambda *args: events.append("copy"),
        remove_data_copy=lambda _: events.append("discard copy"),
    )
    monkeypatch.setattr(deployment_api, "LocalDocker", lambda identifier: previous_docker if identifier == previous.id else candidate_docker)
    monkeypatch.setattr(deployment_api.public_tunnels, "suspend", lambda _: None)
    monkeypatch.setattr(deployment_api, "wait_http", lambda *args, **kwargs: 33000)

    def fail_public(*args):
        if not persistent:
            assert prior_state == "running"
        events.append("verify failed")
        raise DockerError("PUBLIC_REPLACEMENT_UNVERIFIED")

    monkeypatch.setattr(deployment_api, "verify_replacement", fail_public)
    deployment_api.run_job(sessionmaker(bind=db_engine), candidate.id, b"fixture", Event())
    db_session.refresh(candidate)
    db_session.refresh(previous)
    assert candidate.status == "failed" and candidate.error_code == "PUBLIC_REPLACEMENT_UNVERIFIED"
    assert not candidate.restore_previous and not candidate.cleanup_pending
    assert previous.status == "running" and previous.public_requested is True
    assert db_session.get(Project, previous.project_id).data_revision is None
    if persistent:
        assert events == ["old stop", "copy", ("create", candidate.id), "candidate start", "verify failed",
                          "candidate remove", "discard copy", "old start"]
    else:
        assert events == [("create", None), "candidate start", "verify failed", "candidate remove"]


def test_failed_replacement_keeps_previous_container_until_recovery_finishes(client, db_session, tmp_path, monkeypatch):
    previous = _seed_deployment(db_session, tmp_path, status="stopped")
    previous.container_id = "a" * 64
    candidate = Deployment(id="e" * 32, project_id=previous.project_id, plan_id=previous.plan_id,
                           replaces_id=previous.id, status="failed", app_port=3000, restore_previous=True)
    db_session.add(candidate)
    db_session.get(User, "owner-1").password_hash = hash_password("test-fixture-password")
    db_session.commit()
    assert client.post("/api/v1/auth/login", headers=CSRF,
                       json={"username": "owner", "password": "test-fixture-password"}).status_code == 200
    reply = client.post(f"/api/v1/deployments/{previous.id}/actions/remove", headers=CSRF)
    assert reply.status_code == 409 and reply.json()["error"]["code"] == "REPLACEMENT_IN_PROGRESS"

    def missing(*_):
        raise DockerError("DOCKER_RESOURCE_MISSING")
    monkeypatch.setattr(deployment_api, "LocalDocker", lambda _: SimpleNamespace(info=missing, container_exists=lambda _: False))
    deployment_api.restore_previous(db_session, candidate)
    assert not candidate.restore_previous and previous.status == "failed" and previous.container_id is None


def test_deferred_public_retirement_requires_the_configured_health_path(db_session, tmp_path, monkeypatch):
    row = _seed_deployment(db_session, tmp_path, error_code="PREVIOUS_CONTAINER_NOT_STOPPED")
    row.public_requested = True
    db_session.add(MonitoringConfig(deployment_id=row.id, values={"mode": "http", "path": "/health"}))
    db_session.commit()
    checked = []
    monkeypatch.setattr(deployment_api.public_tunnels, "prepare", lambda row, revoked, path: checked.append(path))
    monkeypatch.setattr(deployment_api, "complete_handoff", lambda *_: pytest.fail("Public health not verified"))
    deployment_api.reconcile_pending_stop(db_session, row.id)
    assert checked == ["/health"]


@pytest.mark.parametrize("older_stopped", [True, False])
def test_uncertain_legacy_rollback_never_restarts_a_second_sqlite_writer(client, db_session, tmp_path, monkeypatch, older_stopped):
    current = _seed_deployment(db_session, tmp_path)
    current.container_id = "a" * 64
    previous = Deployment(id="e" * 32, project_id=current.project_id, plan_id=current.plan_id, status="stopped",
                          app_port=3000, progress=100, image_id="image", container_id="b" * 64,
                          created_at=current.created_at - timedelta(seconds=1))
    db_session.add(previous)
    db_session.get(Plan, current.plan_id).plan_json = {"persistent_data_dir": "/stackpilot-data"}
    db_session.get(User, "owner-1").password_hash = hash_password("test-fixture-password")
    db_session.commit()
    assert client.post("/api/v1/auth/login", headers=CSRF,
                       json={"username": "owner", "password": "test-fixture-password"}).status_code == 200
    calls = []

    def previous_control(action, _):
        calls.append("older " + action)
        raise DockerError("DOCKER_TIMEOUT")

    previous_docker = SimpleNamespace(require_owned=lambda *_: None, _metadata=lambda *_: "image",
                                      control=previous_control, info=lambda *_: ("exited" if older_stopped else "running", None))
    current_docker = SimpleNamespace(control=lambda action, _: calls.append("newer " + action))
    monkeypatch.setattr(deployment_api, "LocalDocker", lambda key: previous_docker if key == previous.id else current_docker)
    monkeypatch.setattr(deployment_api, "checked_project_path", lambda *_: tmp_path)
    monkeypatch.setattr(deployment_api, "wait_http", lambda *_: 33000)
    reply = client.post(f"/api/v1/deployments/{current.id}/rollback", headers=CSRF,
                        json={"target": previous.id, "confirmed": True})
    assert reply.status_code == 503
    assert calls == ["newer stop", "older start", "older stop"] + (["newer start"] if older_stopped else [])
    db_session.refresh(current)
    assert current.rollback_recovery_id == (None if older_stopped else previous.id)
    if not older_stopped:
        restart = client.post(f"/api/v1/deployments/{current.id}/actions/restart", headers=CSRF)
        assert restart.status_code == 409 and restart.json()["error"]["code"] == "REPLACEMENT_IN_PROGRESS"


@pytest.mark.parametrize("failure", ["APP_START_TIMEOUT", "DOCKER_PORT_CONFLICT", "DOCKER_TIMEOUT"])
def test_failed_rollback_recovery_unlocks_project_only_after_both_containers_stop(db_session, tmp_path, monkeypatch, failure):
    current = _seed_deployment(db_session, tmp_path, status="stopped")
    current.container_id = "a" * 64
    older = Deployment(id="e" * 32, project_id=current.project_id, plan_id=current.plan_id,
                       container_id="b" * 64, status="stopped", app_port=3000)
    current.rollback_recovery_id = older.id
    db_session.add(older)
    db_session.commit()
    states = {current.id: "exited", older.id: "exited"}

    def adapter(identifier):
        def control(action, _):
            if action == "start":
                assert states[older.id] == "exited"
                if failure != "APP_START_TIMEOUT":
                    raise DockerError(failure)
            states[identifier] = "running" if action == "start" else "exited"
        return SimpleNamespace(control=control, info=lambda *_: (states[identifier], None))

    def no_http(*_):
        raise DockerError(failure)

    monkeypatch.setattr(deployment_api, "LocalDocker", adapter)
    monkeypatch.setattr(deployment_api, "wait_http", no_http)
    deployment_api.recover_rollback(db_session, current)
    assert all(state == "exited" for state in states.values())
    assert current.rollback_recovery_id is None and current.status == "exited"
    assert current.error_code == "ROLLBACK_RECOVERY_FAILED"


def test_health_check_rejects_ssrf_and_does_not_follow_redirects(client, db_session, tmp_path):
    deployment = _seed_deployment(db_session, tmp_path, status="running")
    from app.core.security import hash_password
    db_session.get(User, "owner-1").password_hash = hash_password("test-fixture-password")
    db_session.commit()
    assert client.post("/api/v1/auth/login", headers=CSRF,
                       json={"username": "owner", "password": "test-fixture-password"}).status_code == 200

    base_cfg = MonitorSettings().model_dump()
    for bad_path in ("http://169.254.169.254/latest", "//evil.invalid/health", "/health\r\nHost: evil.invalid"):
        res = client.post(f"/api/v1/deployments/{deployment.id}/monitoring/config", headers=CSRF,
                          json={**base_cfg, "path": bad_path})
        assert res.status_code == 422

    target_hits = []

    class TargetHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            target_hits.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    target = HTTPServer(("127.0.0.1", 0), TargetHandler)
    target_port = target.server_address[1]

    class RedirectHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target_port}/secret")
            self.end_headers()

        def log_message(self, *args):
            pass

    redirector = HTTPServer(("127.0.0.1", 0), RedirectHandler)
    t1 = Thread(target=target.serve_forever, daemon=True)
    t2 = Thread(target=redirector.serve_forever, daemon=True)
    t1.start()
    t2.start()
    try:
        ok, _elapsed, code = check_endpoint(redirector.server_address[1], MonitorSettings(path="/health"))
        assert ok is False and code == 302
        assert target_hits == []
    finally:
        redirector.shutdown()
        target.shutdown()
        redirector.server_close()
        target.server_close()


def test_incident_alert_cooldown_suppresses_and_resumes_notifications(db_session, tmp_path):
    deployment = _seed_deployment(db_session, tmp_path, status="running")
    cfg = MonitorSettings(failures=1, cooldown=300)
    bad = {"state": "running", "docker_available": True, "checked": True, "health": "unhealthy", "failure_count": 1, "http_status": 503}
    good = {"state": "running", "docker_available": True, "checked": True, "health": "healthy", "success_count": 1, "http_status": 200}

    record_incidents(db_session, deployment, bad, [], cfg, 1000)
    db_session.commit()
    record_incidents(db_session, deployment, good, [bad], cfg, 1100)
    db_session.commit()
    # Reopen within cooldown (1200 - 1100 = 100 < 300): notify must be False.
    record_incidents(db_session, deployment, bad, [good], cfg, 1200)
    db_session.commit()
    record_incidents(db_session, deployment, good, [bad], cfg, 1300)
    db_session.commit()
    # Reopen after cooldown (1650 - 1300 = 350 >= 300): notify must be True.
    record_incidents(db_session, deployment, bad, [good], cfg, 1650)
    db_session.commit()

    opens = list(db_session.scalars(
        select(IncidentEvent).where(IncidentEvent.action == "open").order_by(IncidentEvent.occurred_at)
    ))
    assert [(e.occurred_at, e.notify) for e in opens] == [(1000, True), (1200, False), (1650, True)]


def test_collector_trims_overflow_samples(db_engine, db_session, tmp_path, monkeypatch):
    deployment = _seed_deployment(db_session, tmp_path, status="stopped")
    now = int(time.time())
    db_session.add_all([MetricSample(deployment_id=deployment.id, sampled_at=now - offset, data={"cpu_percent": offset})
                        for offset in (60, 50, 40, 30, 20, 10)])
    db_session.commit()

    monkeypatch.setattr(monitoring_service, "MAX_SAMPLES", 3)
    Collector(sessionmaker(bind=db_engine)).collect()

    remaining = list(db_session.scalars(select(MetricSample.sampled_at).order_by(MetricSample.sampled_at)))
    assert remaining == [now - 30, now - 20, now - 10]

