import json
from pathlib import Path
import stat
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.core.security import hash_password
from app.db.deployments import Deployment
from app.db.models import User
from app.db.monitoring import Incident, IncidentEvent, MetricSample
from app.services import project_intelligence as intelligence
from app.services.project_files import UnsafePath, checked_path
from app.services.monitoring import Collector, RETENTION_SECONDS
from tests.unit.test_auth import CSRF


@pytest.fixture
def signed_in(client, monkeypatch, tmp_path):
    # Windows pytest normally uses LocalAppData/Temp. Give the test a separate
    # sensitive boundary so the source fixtures exercise the real path checks.
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path.with_name(tmp_path.name + "-sensitive")))
    response = client.post("/api/v1/auth/setup", headers=CSRF,
                           json={"username": "reviewer", "password": "test-fixture-password"})
    assert response.status_code == 201
    return client


@pytest.fixture
def node_project(tmp_path):
    project = tmp_path / "express-app"
    project.mkdir()
    (project / "package.json").write_text(json.dumps({
        "dependencies": {"express": "^5.0.0"},
        "engines": {"node": ">=22"},
        "scripts": {"start": "node app.js"},
    }))
    (project / "package-lock.json").write_text("{}")
    (project / "app.js").write_text("app.listen(3000);\nprocess.env.DATABASE_URL;")
    (project / ".env.example").write_text("DATABASE_URL=private-fixture-value")
    (project / ".env").write_text("DB_PASSWORD=private-fixture-value")
    return project


def post(client, route, payload=None):
    return client.post("/api/v1" + route, headers=CSRF, json=payload)


def authorize(client, root):
    preview = post(client, "/import-roots/preview", {"path": str(root)})
    assert preview.status_code == 200
    confirmed = post(client, "/import-roots/confirm", {
        "confirmation_token": preview.json()["confirmation_token"],
    })
    assert confirmed.status_code == 201
    return confirmed.json()["id"]


def import_project(client, folder):
    preview = post(client, "/projects/preview", {"path": str(folder)})
    assert preview.status_code == 200
    payload = {"confirmation_token": preview.json()["confirmation_token"]}
    result = post(client, "/projects/import", payload)
    assert result.status_code == 201
    assert post(client, "/projects/import", payload).status_code == 410
    return "/projects/" + result.json()["id"]


def test_unsupported_project_cannot_deploy(signed_in, tmp_path):
    project = tmp_path / "unsupported"
    project.mkdir()
    (project / "main.go").write_text("package main\nfunc main() {}")
    authorize(signed_in, tmp_path)
    path = import_project(signed_in, project)
    assert post(signed_in, path + "/analyze").status_code == 200
    plan = post(signed_in, path + "/plans").json()
    assert plan["status"] == "blocked"
    denied = post(signed_in, f"/plans/{plan['id']}/deploy", {"plan_hash": plan["plan_hash"]})
    assert denied.status_code == 409
    assert denied.json()["error"]["code"] == "UNSUPPORTED_DEPLOYMENT"
    assert signed_in.get("/api/v1/deployments").json() == []


def test_deployment_logs_redact_legacy_records(signed_in, node_project, db_session):
    authorize(signed_in, node_project.parent)
    route = import_project(signed_in, node_project)
    post(signed_in, route + "/analyze")
    plan = post(signed_in, route + "/plans").json()
    db_session.add(Deployment(
        id="1" * 32, project_id=route.rsplit("/", 1)[1], plan_id=plan["id"],
        status="removed", app_port=3000,
        build_log='{"api_key": "fixture-marker"}\nbuild completed',
        runtime_log="Cookie: stackpilot_session=fixture-marker\n2026-01-01T00:00:00Z ERROR server started",
    ))
    db_session.commit()

    response = signed_in.get(f"/api/v1/deployments/{'1' * 32}/logs")
    assert response.status_code == 200
    assert "fixture-marker" not in response.text
    assert "build completed" in response.json()["build"]
    assert "server started" in response.json()["runtime"]
    filtered = signed_in.get(f"/api/v1/deployments/{'1' * 32}/log-entries", params={
        "level": "error", "search": "SERVER", "since": 1767225600,
    })
    assert [row["timestamp"] for row in filtered.json()["entries"]] == [1767225600]
    exported = signed_in.get(f"/api/v1/deployments/{'1' * 32}/log-entries?export=true")
    assert exported.headers["Content-Type"].startswith("text/plain")
    assert "fixture-marker" not in exported.text


def test_monitoring_range_and_retention_use_sqlite(signed_in, node_project, db_session):
    authorize(signed_in, node_project.parent)
    route = import_project(signed_in, node_project)
    post(signed_in, route + "/analyze")
    plan = post(signed_in, route + "/plans").json()
    identifier = "2" * 32
    db_session.add(Deployment(id=identifier, project_id=route.rsplit("/", 1)[1], plan_id=plan["id"],
                              status="removed", app_port=3000))
    db_session.commit()
    now = int(time.time())
    db_session.add_all([MetricSample(deployment_id=identifier, sampled_at=when, data={"cpu_percent": value})
                        for when, value in ((now - 20, 0), (now - 600, 20), (now - RETENTION_SECONDS - 20, 75))])
    db_session.commit()
    route = f"/api/v1/deployments/{identifier}/monitoring"
    short = signed_in.get(route, params={"window": "5m"}).json()
    longer = signed_in.get(route, params={"window": "15m"}).json()
    assert short["statistics"]["cpu_percent"]["average"] == 0
    assert short["sample"]["health"] == "stopped"
    assert longer["statistics"]["cpu_percent"] == {"min": 0, "max": 20, "average": 10}
    factory = sessionmaker(bind=db_session.get_bind())
    Collector(factory).collect()
    with factory() as session:
        stamps = list(session.scalars(select(MetricSample.sampled_at)))
    assert set(stamps) == {now - 20, now - 600}


def test_monitoring_notifications_are_owner_scoped(signed_in, node_project, db_session):
    authorize(signed_in, node_project.parent)
    route = import_project(signed_in, node_project)
    post(signed_in, route + "/analyze")
    plan = post(signed_in, route + "/plans").json()
    deployment_id = "3" * 32
    db_session.add(Deployment(id=deployment_id, project_id=route.rsplit("/", 1)[1], plan_id=plan["id"],
                              status="removed", app_port=3000))
    db_session.flush()
    now = int(time.time())
    incident = Incident(deployment_id=deployment_id, category="health", state="open", severity="error",
                        detected_at=now, last_seen_at=now, diagnosis={"title": "Fixture incident"})
    db_session.add(incident)
    db_session.flush()
    db_session.add(IncidentEvent(incident_id=incident.id, occurred_at=now, action="open", notify=True))
    db_session.add(User(username="other-fixture", password_hash=hash_password("disposable-test-password")))
    db_session.commit()
    incident_id = incident.id
    assert signed_in.get("/api/v1/notifications").json()["unread"] == 1
    assert post(signed_in, "/auth/logout").status_code == 204
    assert post(signed_in, "/auth/login", {"username": "other-fixture", "password": "disposable-test-password"}).status_code == 200
    assert signed_in.get(f"/api/v1/incidents/{incident_id}").status_code == 404
    assert signed_in.get(f"/api/v1/deployments/{deployment_id}/monitoring").status_code == 404
    assert signed_in.get("/api/v1/notifications").json() == {"unread": 0, "items": []}
    assert post(signed_in, "/notifications/read").status_code == 204
    assert db_session.scalar(select(IncidentEvent.read_at)) is None


def test_import_analysis_and_approval(signed_in, node_project, caplog):
    client = signed_in
    authorize(client, node_project.parent)
    route = import_project(client, node_project)
    assert len(client.get("/api/v1/projects").json()) == 1
    assert post(client, "/projects/preview", {"path": str(node_project)}).status_code == 409
    result = post(client, route + "/analyze")
    assert result.status_code == 200
    assert "private-fixture-value" not in result.text
    analysis = result.json()
    assert analysis["framework"] == "Express"
    assert analysis["port"] == 3000
    assert analysis["env_names"] == ["DATABASE_URL"]
    assert analysis == client.get("/api/v1" + route + "/analyses/latest").json()

    created = post(client, route + "/plans")
    assert created.status_code == 201
    plan = created.json()
    assert plan["status"] == "ready"
    listing = client.get("/api/v1/projects").json()
    assert listing[0]["latest_analysis"]["framework"] == "Express"
    assert listing[0]["latest_plan_status"] == "ready"
    dockerfile = client.get(f"/api/v1/plans/{plan['id']}/dockerfile-preview")
    assert dockerfile.status_code == 200
    assert "RUN npm ci" in dockerfile.json()["dockerfile"]
    assert "private-fixture-value" not in dockerfile.text
    assert plan["start_command"] == ["npm", "run", "start"]
    plan_route = "/plans/" + plan["id"]
    assert post(client, plan_route + "/approve", {"plan_hash": "0" * 64}).status_code == 409
    payload = {"plan_hash": plan["plan_hash"]}
    approved = post(client, plan_route + "/approve", payload)
    assert approved.status_code == 200
    assert approved.json() == post(client, plan_route + "/approve", payload).json()
    assert client.get("/api/v1" + plan_route).json()["approved"]
    assert post(client, plan_route + "/reject", payload).status_code == 200
    assert post(client, plan_route + "/approve", payload).status_code == 409
    assert post(client, route + "/archive").status_code == 204
    assert node_project.joinpath("package.json").is_file()
    assert client.get("/api/v1/projects").json() == []
    assert "private-fixture-value" not in caplog.text


def test_stale_plan_and_revocation(signed_in, node_project):
    client = signed_in
    root = authorize(client, node_project.parent)
    route = import_project(client, node_project)
    assert post(client, route + "/analyze").status_code == 200
    plan = post(client, route + "/plans").json()
    path = "/plans/" + plan["id"]
    (node_project / "app.js").write_text("app.listen(3001)")
    stale = post(client, path + "/approve", {"plan_hash": plan["plan_hash"]})
    assert stale.json()["error"]["code"] == "STALE_ANALYSIS"
    assert client.get("/api/v1" + path).json()["status"] == "superseded"
    assert post(client, route + "/analyze").status_code == 200
    successor = post(client, route + "/plans").json()
    assert successor["version"] == 2
    assert client.delete("/api/v1/import-roots/" + root, headers=CSRF).status_code == 204
    assert post(client, route + "/analyze").json()["error"]["code"] == "IMPORT_ROOT_REVOKED"


def test_path_checks(signed_in, tmp_path):
    client = signed_in
    safe = tmp_path / "safe"
    safe.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    assert post(client, "/projects/preview", {"path": str(safe)}).status_code == 403
    for path in (str(Path.home()), str(tmp_path.anchor), "relative"):
        assert post(client, "/import-roots/preview", {"path": path}).status_code == 422
    authorize(client, safe)
    assert post(client, "/projects/preview", {"path": str(outside)}).status_code == 403
    assert post(client, "/projects/preview", {"path": str(safe / ".." / "outside")}).status_code == 422


def test_symlink_or_junction(signed_in, tmp_path):
    import os
    import subprocess

    safe = tmp_path / "safe"
    safe.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    link = safe / "link"
    if os.name == "nt":
        result = subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(link), str(outside)],
                                capture_output=True)
        if result.returncode:
            pytest.skip("This Windows test environment cannot create junctions.")
    else:
        link.symlink_to(outside, target_is_directory=True)
    authorize(signed_in, safe)
    assert post(signed_in, "/projects/preview", {"path": str(link)}).status_code == 422


def test_unauthenticated_and_missing_csrf(client, signed_in):
    assert signed_in.post("/api/v1/projects/preview", json={"path": "/"}).status_code == 403
    assert post(client, "/auth/logout").status_code == 204
    assert client.get("/api/v1/projects").status_code == 401
    assert post(client, "/projects/preview", {"path": "/"}).status_code == 401


def test_reparse_point_in_path_chain_is_rejected(tmp_path, monkeypatch):
    boundary = tmp_path / "reparse"
    boundary.mkdir()
    original = Path.lstat

    def lstat(path):
        if path == boundary:
            return SimpleNamespace(st_mode=stat.S_IFDIR,
                                   st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return original(path)

    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(UnsafePath):
        checked_path(boundary / "child")


def test_project_detail_requires_ownership(signed_in, db_session, node_project):
    from app.core.security import hash_password
    from app.db.models import User

    authorize(signed_in, node_project.parent)
    route = import_project(signed_in, node_project)
    other = {"username": "other-reviewer", "password": "another-test-fixture"}
    db_session.add(User(username=other["username"], password_hash=hash_password(other["password"])))
    db_session.commit()
    assert post(signed_in, "/auth/logout").status_code == 204
    assert post(signed_in, "/auth/login", other).status_code == 200
    assert signed_in.get("/api/v1" + route).status_code == 404
    assert post(signed_in, route + "/archive").status_code == 404


def test_python_detection_and_checks(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[project]\nrequires-python = ">=3.12"\ndependencies = ["fastapi"]')
    (tmp_path / "requirements.txt").write_text("fastapi\nuvicorn\n")
    (tmp_path / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n")
    report, _ = intelligence.analyze(tmp_path)
    assert report["framework"] == "FastAPI"
    assert report["start_command"][1] == "main:app"
    assert report["runtime_requirement"] == ">=3.12"
    assert intelligence.make_plan(report)["blockers"] == []
    assert intelligence.score_checks([
        {"weight": 15, "status": "pass"}, {"weight": 5, "status": "fail"},
        {"weight": 80, "status": "not_assessed"},
    ]) == (75, 20)


def test_malformed_unsupported_and_budget(tmp_path, monkeypatch):
    report, _ = intelligence.analyze(tmp_path)
    assert report["language"] is None
    assert report["blockers"]
    (tmp_path / "package.json").write_text("{ broken")
    report, _ = intelligence.analyze(tmp_path)
    assert report["language"] == "Node.js"
    assert "dependency_manifest_parseable" in report["blockers"]
    monkeypatch.setattr(intelligence, "MAX_FILE_BYTES", 1)
    report, _ = intelligence.analyze(tmp_path)
    assert report["status"] == "budget_exhausted"
    assert "SCAN_INCOMPLETE" in report["blockers"]
