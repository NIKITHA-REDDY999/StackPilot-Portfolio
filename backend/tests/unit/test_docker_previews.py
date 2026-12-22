from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired

import pytest

from app.services import docker_status
from app.services.dockerfile_preview import IGNORE, dockerfile_proposal


@pytest.mark.parametrize("case,expected", [
    ("missing", "not_installed"), ("timeout", "unavailable"),
    ("bad_version", "unavailable"), ("healthy", "available"),
])
def test_status_uses_only_local_pipe(monkeypatch, case, expected):
    if docker_status.os.name != "nt":
        pytest.skip("Docker Desktop installation path is Windows-specific")
    monkeypatch.setenv("DOCKER_HOST", "tcp://example.invalid:2375")
    monkeypatch.setenv("DOCKER_CONTEXT", "unused-remote")
    monkeypatch.setattr(Path, "is_file", lambda self: case != "missing")

    def call(command, **options):
        assert command[1:5] == ["--host", docker_status.LOCAL_PIPE, "version", "--format"]
        assert options["timeout"] == 3
        assert not any(key.upper().startswith("DOCKER_") for key in options["env"])
        if case == "timeout":
            raise TimeoutExpired(command, 3)
        return CompletedProcess(command, 0, "29.2.1\n" if case == "healthy" else "invalid output", "")

    monkeypatch.setattr(docker_status.subprocess, "run", call)
    response = docker_status.docker_status()
    assert response["status"] == expected
    assert response["version"] == ("29.2.1" if expected == "available" else None)


def test_runtime_probe_does_not_gate_health(client, monkeypatch):
    monkeypatch.setattr("app.api.health.docker_status", lambda: {"status": "unavailable", "version": None})
    assert client.get("/api/v1/system/docker").status_code == 401
    assert client.get("/api/v1/health").json()["database"] == "ok"
    assert client.post("/api/v1/auth/setup", headers={"X-StackPilot-Request": "1"},
                       json={"username": "test-docker", "password": "fixture-password"}).status_code == 201
    response = client.get("/api/v1/system/docker")
    assert response.status_code == 200
    assert response.json() == {"status": "unavailable", "version": None}


@pytest.mark.parametrize("plan,expected", [
    ({"framework": "FastAPI", "runtime_requirement": ">=3.12", "container_port": 8000,
      "start_command": ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"],
      "install_command": ["python", "-m", "pip", "install", "-r", "requirements.txt"]}, "USER 10001:10001"),
    ({"framework": "Express", "runtime_requirement": ">=22", "container_port": 3000,
      "start_command": ["npm", "run", "start"], "install_command": ["npm", "ci"]}, "USER node"),
])
def test_dockerfile_proposal(plan, expected):
    dockerfile = dockerfile_proposal(plan)
    assert dockerfile is not None and expected in dockerfile
    assert "CMD [" in dockerfile
    assert ".env*" in IGNORE and "**/node_modules" in IGNORE
    assert dockerfile_proposal({**plan, "start_command": ["sh", "-c", "invalid"]}) is None
    assert dockerfile_proposal({**plan, "blockers": ["SCAN_INCOMPLETE"]}) is None
    assert dockerfile_proposal({**plan, "container_port": "8000\nRUN unwanted"}) is None
