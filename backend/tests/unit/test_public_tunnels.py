from threading import RLock
import os
import sqlite3
import time
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.api.deployments import DeployRequest
from app.services import public_tunnels as service
from app.services.local_docker import DockerError


@pytest.mark.skipif(os.name != "nt", reason="Windows launcher")
def test_shutdown_record_keeps_the_original_database_after_the_shell_changes(tmp_path, monkeypatch):
    import launcher

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "profile"))
    original = tmp_path / "custom" / "stackpilot.db"
    launcher.remember_shutdown_db(original)
    monkeypatch.setenv("STACKPILOT_DATA_DIR", str(tmp_path / "other-shell"))
    assert launcher.pending_shutdown_db() == original
    with pytest.raises(RuntimeError, match="could not confirm public access stopped"):
        launcher.complete_public_shutdown()
    assert launcher.pending_shutdown_db() == original
    checked = []
    monkeypatch.setattr(launcher, "confirm_public_shutdown", lambda path, **_: checked.append(path))
    launcher.complete_public_shutdown()
    assert checked == [original] and launcher.pending_shutdown_db() is None


def test_shutdown_retries_owned_tunnel_cleanup_after_the_api_exits(tmp_path, monkeypatch):
    path = tmp_path / "fixture.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE deployments (id TEXT, public_requested BOOLEAN)")
        db.executemany("INSERT INTO deployments VALUES (?, ?)", [("a" * 32, True), ("b" * 32, False), ("c" * 32, None)])
    seen = []

    def remove(docker):
        seen.append(docker.id)
        if docker.id == "a" * 32:
            raise DockerError("DOCKER_TIMEOUT")

    monkeypatch.setattr(service.TunnelDocker, "remove_tunnel", remove)
    with pytest.raises(DockerError, match="PUBLIC_REVOCATION_PENDING"):
        service.remove_saved_tunnels(path)
    assert seen == ["a" * 32, "b" * 32]
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT public_requested FROM deployments").fetchall() == [(1,), (0,), (None,)]


def test_public_deployment_requires_a_real_boolean_and_accepts_no_destination():
    plan = {"plan_hash": "a" * 64}
    assert DeployRequest.model_validate(plan).public_consent is False
    assert DeployRequest.model_validate({**plan, "public_consent": True}).public_consent is True
    for invalid in ({"public_consent": "true"}, {"public_consent": 1}, {"url": "http://127.0.0.1:8000"}):
        with pytest.raises(ValidationError):
            DeployRequest.model_validate({**plan, **invalid})


def test_cloudflared_only_targets_the_owned_container_namespace(monkeypatch):
    docker = service.TunnelDocker("a" * 32)
    owned = "b" * 64
    monkeypatch.setattr(docker, "_owned", lambda kind: [owned])
    monkeypatch.setattr(docker, "sidecar", lambda origin: ("d" * 64, "created"))
    calls = []
    monkeypatch.setattr(docker, "run", lambda *args, **kwargs: calls.append(args))
    with pytest.raises(DockerError, match="DOCKER_RESOURCE_MISSING"):
        docker.launch("c" * 64, 3000)
    with pytest.raises(DockerError, match="PUBLIC_ORIGIN_INVALID"):
        docker.launch(owned, "8000 --bogus")
    docker.launch(owned, 3000)
    args, start = calls
    assert args[:2] == ("container", "create")
    assert start == ("container", "start", "d" * 64)
    assert args[args.index("--network") + 1] == f"container:{owned}"
    assert args[-1] == "http://127.0.0.1:3000"
    assert "--pull=never" in args and "--read-only" in args
    assert "--publish" not in args and "--mount" not in args


def test_tunnel_cleanup_ignores_other_docker_containers(monkeypatch):
    docker = service.TunnelDocker("a" * 32)
    foreign, owned = "c" * 64, "b" * 64
    monkeypatch.setattr(docker, "_labeled", lambda kind, label: [foreign, owned])
    deleted = []

    def run(*args, **kwargs):
        if args[1] == "inspect":
            name = docker.name + "-tunnel" if args[-1] == owned else "unrelated"
            return f"/{name} running other-network {service.CLOUDFLARED}"
        deleted.append(args[-1])

    monkeypatch.setattr(docker, "run", run)
    with pytest.raises(DockerError, match="PUBLIC_ORIGIN_INVALID"):
        docker.sidecar("d" * 64)
    docker.remove_tunnel()
    assert deleted == [owned]


def test_only_valid_provider_log_lines_can_supply_the_hostname(monkeypatch):
    docker = service.TunnelDocker("a" * 32)
    monkeypatch.setattr(docker, "run", lambda *args, **kwargs: (
        "INF | https://localhost:8000/ |\nINF | https://example.trycloudflare.com.attacker.invalid |\n"
        "INF | https://real-fixture.trycloudflare.com |"
    ))
    assert docker.generated_url("fixture") == "https://real-fixture.trycloudflare.com"
    for url in ("https://fixture.trycloudflare.com@127.0.0.1", "https://fixture.trycloudflare.com:8000", "http://fixture.trycloudflare.com"):
        assert not service.verify_public(url, 200, "/")


def test_https_verification_only_follows_bounded_same_host_redirects(monkeypatch):
    seen = []

    def request(self, _method, path, **_kwargs):
        seen.append(self.host)
        code = 200 if path == "/login" else request.status
        payload = f"HTTP/1.1 {code} Fixture\r\nLocation: {request.location}\r\n\r\n".encode()
        self.sock = SimpleNamespace(settimeout=lambda _: None, recv=lambda _: payload, close=lambda: None)

    monkeypatch.setattr(service.HTTPSConnection, "request", request)
    url = "https://fixture.trycloudflare.com"
    request.status = 302
    request.location = "/login"
    assert service.verify_public(url, 302, "/")
    assert not service.verify_public(url, 200, "/")
    for request.location in ("http://127.0.0.1:8000/", "//localhost/", r"/\localhost/", "/"):
        assert not service.verify_public(url, 302, "/")
    request.status = 502
    assert not service.verify_public(url, 200, "/")
    assert seen == ["fixture.trycloudflare.com"] * 8


def test_tunnel_rebinds_after_docker_changes_the_host_port(monkeypatch):
    controller = service.PublicTunnels()
    row = SimpleNamespace(
        id="a" * 32, container_id="b" * 64, status="running", public_requested=True,
        host_port=42000, app_port=3000, error_code=None,
    )
    launched = []
    removed = []
    monkeypatch.setattr(service.TunnelDocker, "info", lambda *_: ("running", 43000))
    monkeypatch.setattr(service.TunnelDocker, "sidecar", lambda *_: (None, None))
    monkeypatch.setattr(service.TunnelDocker, "installed", lambda *_: None)
    monkeypatch.setattr(service.TunnelDocker, "launch", lambda _, *args: launched.append(args))
    monkeypatch.setattr(service.TunnelDocker, "remove_tunnel", lambda _: removed.append(row.id))

    def health(connection, _):
        assert connection.host == "127.0.0.1" and connection.port == 43000
        return 200, None

    monkeypatch.setattr(service, "health", health)
    controller.prepare(row, False, "/")
    assert row.host_port == 43000 and removed == [row.id]
    assert launched == [(row.container_id, 3000)]


def test_public_url_is_hidden_until_verified_and_after_health_failure(monkeypatch):
    controller = service.PublicTunnels()
    deployment = SimpleNamespace(id="a" * 32, public_requested=True, status="running")
    state = service.TunnelState("verifying", "Verifying", began=time.monotonic(), item="owned")
    controller.record(deployment.id, state)
    url = "https://fixture.trycloudflare.com"
    assert controller.view(deployment).url is None
    monkeypatch.setattr(service, "verify_public", lambda *_: True)
    controller.check(deployment.id, state, url, 200, "/", RLock())
    verified = controller.view(deployment)
    assert verified.url == url and verified.started_at
    assert controller.view(deployment, available=False).url is None
    monkeypatch.setattr(service, "verify_public", lambda *_: False)
    controller.check(deployment.id, verified, url, 200, "/", RLock())
    assert controller.view(deployment).url is None
    deployment.public_requested = False
    controller.states.pop(deployment.id)
    monkeypatch.setattr(service, "verify_public", lambda *_: True)
    controller.check(deployment.id, verified, url, 200, "/", RLock())
    assert controller.view(deployment).status == "stopping"
    assert controller.view(deployment).url is None
