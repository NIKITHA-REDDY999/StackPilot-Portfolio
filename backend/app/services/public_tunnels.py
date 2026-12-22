"""Cloudflare Quick Tunnels scoped to the network namespace of one owned app."""

from collections import deque
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from http.client import HTTPConnection, HTTPSConnection, HTTPException
import re
import sqlite3
from threading import Event, Thread
import time
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.db.deployments import Deployment
from app.db.monitoring import MonitoringConfig
from app.db.projects import AllowedRoot, Project
from app.services.local_docker import DockerError, LocalDocker
from app.services.monitoring import MonitorSettings

CLOUDFLARED = ("docker.io/cloudflare/cloudflared@sha256:"
               "cfe98613e211b393c5dd7dfd7adc4d302a16d87d7601b5f193edf343cc1e0254")
TUNNEL_LABEL = "io.stackpilot.quick-tunnel"
URL_PATTERN = re.compile(r"https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.trycloudflare\.com")
RETRY = 45
VERIFY_TIMEOUT = 90
HEALTH_FRESHNESS = 30


class TunnelDocker(LocalDocker):
    def installed(self):
        try:
            self.run("image", "inspect", "--format", "{{.Id}}", CLOUDFLARED, timeout=20)
        except DockerError as exc:
            if exc.code == "DOCKER_COMMAND_FAILED":
                raise DockerError("PUBLIC_IMAGE_MISSING") from exc
            raise

    def sidecar(self, origin=None):
        for item in self._labeled("container", f"{TUNNEL_LABEL}={self.id}"):
            meta = self.run("container", "inspect", "--format",
                            "{{.Name}} {{.State.Status}} {{.HostConfig.NetworkMode}} {{.Config.Image}}", item, timeout=12)
            fields = meta.split()
            if len(fields) != 4:
                raise DockerError("DOCKER_OUTPUT_INVALID")
            name, state, network, image = fields
            if name == f"/{self.name}-tunnel":
                if origin and (network != f"container:{origin}" or image != CLOUDFLARED):
                    raise DockerError("PUBLIC_ORIGIN_INVALID")
                return item, state
        return None, None

    def launch(self, container_id, app_port):
        self.require_owned("container", container_id)
        if not re.fullmatch(r"[a-f0-9]{64}", container_id) or type(app_port) is not int or not 1024 <= app_port <= 65535:
            raise DockerError("PUBLIC_ORIGIN_INVALID")
        # Sharing only this app's network namespace prevents a recycled host
        # port from routing a still-running Quick Tunnel to another service.
        self.run(
            "container", "create", "--pull=never", "--name", f"{self.name}-tunnel",
            "--label", f"{TUNNEL_LABEL}={self.id}", "--network", f"container:{container_id}",
            "--memory", "128m", "--memory-swap", "128m", "--cpus", "0.25", "--pids-limit", "64",
            "--read-only", "--user", "65532:65532", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges:true", "--log-driver", "local",
            "--log-opt", "max-size=1m", "--log-opt", "max-file=2", CLOUDFLARED,
            "tunnel", "--no-autoupdate", "--protocol", "http2", "--metrics", "127.0.0.1:0",
            "--url", f"http://127.0.0.1:{app_port}", timeout=15,
        )
        item, _ = self.sidecar(container_id)
        if not item:
            raise DockerError("PUBLIC_ORIGIN_INVALID")
        self.run("container", "start", item, timeout=12)

    def remove_tunnel(self):
        item, _ = self.sidecar()
        if item:
            self.run("container", "rm", "-f", item, timeout=12)

    def generated_url(self, item):
        logs = self.run("container", "logs", "--tail", "100", item, timeout=12)
        for line in logs.splitlines():
            match = re.search(r"\|\s+(" + URL_PATTERN.pattern + r")\s+\|", line)
            if match:
                return match[1]
        return None


def remove_saved_tunnels(db_path):
    """Recover after the API has stopped, while the launcher still owns its lock."""
    if not db_path.is_file():
        return
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        columns = {column[1] for column in db.execute("PRAGMA table_info(deployments)")}
        if "public_requested" not in columns:
            return
        identifiers = [row[0] for row in db.execute("SELECT id FROM deployments WHERE public_requested IS NOT NULL")]
    pending = False
    for identifier in identifiers:
        try:
            TunnelDocker(identifier).remove_tunnel()
        except (DockerError, ValueError):
            pending = True
    if pending:
        raise DockerError("PUBLIC_REVOCATION_PENDING")


def public_health_path(db, identifier):
    stored = db.get(MonitoringConfig, identifier)
    config = MonitorSettings.model_validate(stored.values) if stored else MonitorSettings()
    return config.path if config.mode == "http" else "/"


def health(connection, path):
    try:
        deadline = time.monotonic() + connection.timeout
        connection.request("GET", path, headers={"Cache-Control": "no-cache"})
        headers = bytearray()
        while b"\r\n\r\n" not in headers and len(headers) < 8192:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            connection.sock.settimeout(remaining)
            chunk = connection.sock.recv(1024)
            if not chunk:
                break
            headers.extend(chunk)
        block, ended, _ = headers.partition(b"\r\n\r\n")
        lowered = block.lower()
        if ended and b"\r\ncf-mitigated:" not in lowered and b"\r\ncf-error-type:" not in lowered:
            status = re.match(rb"HTTP/1\.[01] ([234][0-9]{2})(?: |\r\n|$)", block)
            if status:
                fields = block.split(b"\r\n")[1:]
                locations = [value.partition(b":")[2].strip() for value in fields if value.lower().startswith(b"location:")]
                return int(status[1]), locations[0].decode("ascii") if len(locations) == 1 else None
    except (OSError, HTTPException, ValueError):
        pass
    finally:
        connection.close()
    return None


def verify_public(url, origin_status, path):
    if origin_status is None or not URL_PATTERN.fullmatch(url):
        return False
    # Follow a bounded number of same-origin redirects without sending credentials.
    expected = urlsplit(url).hostname
    response = health(HTTPSConnection(expected, timeout=3), path)
    if not response or response[0] != origin_status:
        return False
    visited = {path}
    for _ in range(3):
        status, location = response
        if not 300 <= status < 400:
            return len(visited) == 1 or 200 <= status < 300 or status in {401, 403}
        if not location or re.search(r"[\s\\\x00-\x1f\x7f]", location):
            return False
        try:
            target = urlsplit(urljoin(url + path, location))
            if (target.scheme != "https" or target.hostname != expected or target.port not in {None, 443}
                    or target.username is not None or target.password is not None):
                return False
        except ValueError:
            return False
        path = (target.path or "/") + (f"?{target.query}" if target.query else "")
        if path in visited:
            return False
        visited.add(path)
        response = health(HTTPSConnection(expected, timeout=3), path)
        if not response:
            return False
    return False


@dataclass(frozen=True)
class TunnelState:
    status: str
    detail: str
    url: str | None = None
    started_at: datetime | None = None
    began: float = 0
    retry_at: float = 0
    item: str | None = None


class PublicTunnels:
    def __init__(self):
        self.states: dict[str, TunnelState] = {}
        self.suspended: set[str] = set()
        self.events: dict[str, deque] = {}

    def record(self, identifier, state):
        previous = self.states.get(identifier)
        if not previous or state.detail != previous.detail:
            stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
            self.events.setdefault(identifier, deque(maxlen=16)).append(f"{stamp} {state.detail}")
        self.states[identifier] = state

    def view(self, row, available=True):
        if row.public_requested is None:
            return None
        if not row.public_requested:
            return TunnelState("stopping", "StackPilot is revoking public access.")
        if not available or row.status != "running":
            return TunnelState("waiting", "Public access waits for a healthy running app.")
        state = self.states.get(row.id)
        if state and (state.status != "verified" or time.monotonic() - state.began < HEALTH_FRESHNESS):
            return state
        return TunnelState("waiting", "Waiting for a current public HTTPS check.")

    def suspend(self, row):
        # Remove synchronously for lifecycle actions. On a Docker error leave
        # consent and the record intact so the worker can retry cleanup.
        if row.public_requested is not None and row.id not in self.suspended:
            self.states.pop(row.id, None)
            TunnelDocker(row.id).remove_tunnel()
            self.suspended.add(row.id)
            if row.id in self.events:
                self.events[row.id].append(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} Public access stopped.")

    def prepare(self, row, revoked, health_path, *, replacing=False):
        """Check the owned app and manage the sidecar under the lifecycle lock."""
        docker = TunnelDocker(row.id)
        if revoked or not row.public_requested or row.status != ("starting" if replacing else "running") or not row.container_id:
            self.suspend(row)
            return None
        now = time.monotonic()
        current = self.states.get(row.id)
        if current and now < current.retry_at:
            return None
        try:
            state, port = docker.info(row.container_id, row.app_port)
            if state == "running" and port and port != row.host_port:
                self.suspend(row)
                current = None
                row.host_port = port
            path = health_path + "?__stackpilot_check=" + uuid4().hex
            origin = health(HTTPConnection("127.0.0.1", port, timeout=2), path) if (
                state == "running" and port is not None and 1024 <= port <= 65535
            ) else None
            if origin is None or (health_path != "/" and not 200 <= origin[0] < 300):
                self.suspend(row)
                self.record(row.id, TunnelState("waiting", "Waiting for the local application health check."))
                return None
            self.suspended.discard(row.id)
            item, state = docker.sidecar(row.container_id)
            if not item or state != "running":
                if current and current.began:
                    raise DockerError("PUBLIC_TUNNEL_EXITED")
                if item:
                    docker.remove_tunnel()
                docker.installed()
                docker.launch(row.container_id, row.app_port)
                self.record(row.id, TunnelState("verifying", "Checking the public HTTPS address.", began=now))
                return None
            if not current or current.item != item:
                current = TunnelState("verifying", "Checking the public HTTPS address.", began=now, item=item)
                self.record(row.id, current)
            url = current.url or docker.generated_url(item)
            if not url and now - current.began >= VERIFY_TIMEOUT:
                raise DockerError("PUBLIC_URL_TIMEOUT")
            return (row.id, current, url, origin[0], path) if url else None
        except DockerError as exc:
            self.failed(row.id, exc.code)
            return None

    def failed(self, identifier, code):
        details = {
            "PUBLIC_IMAGE_MISSING": "The approved Cloudflare image is missing.",
            "PUBLIC_TUNNEL_EXITED": "The Cloudflare tunnel stopped. StackPilot will retry.",
            "PUBLIC_URL_TIMEOUT": "Cloudflare did not return an address in time. StackPilot will retry.",
            "PUBLIC_CHECK_FAILED": "The public address did not answer as expected. StackPilot will retry.",
        }
        self.record(identifier, TunnelState(
            "unavailable", details.get(code, "The public tunnel is unavailable. StackPilot will retry."),
            retry_at=time.monotonic() + RETRY,
        ))
        try:
            TunnelDocker(identifier).remove_tunnel()
        except DockerError:
            pass

    def monitor(self, factory, operations, shutdown_marker=None, *, active_job=lambda _: False, recover=lambda _: None):
        stop = Event()

        def work():
            try:
                while not stop.is_set() and not (shutdown_marker and shutdown_marker.exists()):
                    try:
                        recover(factory)
                        with factory() as db:
                            ids = db.scalars(select(Deployment.id).where(Deployment.public_requested.is_not(None))).all()
                        for identifier in ids:
                            if stop.is_set() or (shutdown_marker and shutdown_marker.exists()):
                                return
                            try:
                                with operations, factory() as db:
                                    row = db.get(Deployment, identifier)
                                    if active_job(identifier):
                                        continue
                                    project = db.get(Project, row.project_id) if row else None
                                    if not row or row.public_requested is None or not project:
                                        continue
                                    root = db.get(AllowedRoot, project.root_id)
                                    revoked = project.archived_at is not None or not root or root.revoked_at is not None
                                    check = self.prepare(row, revoked, public_health_path(db, identifier))
                                    if not row.public_requested or revoked or row.status in {"failed", "cancelled", "removed"}:
                                        row.public_requested = None
                                        self.suspended.discard(identifier)
                                    if db.is_modified(row):
                                        db.commit()
                            except (DockerError, SQLAlchemyError):
                                continue
                            if check:
                                self.check(*check, operations)
                    except (DockerError, OSError, SQLAlchemyError):
                        pass
                    stop.wait(4)
            finally:
                # The Windows launcher stops this worker before killing the API.
                clean = True
                try:
                    with operations, factory() as db:
                        for row in db.scalars(select(Deployment).where(Deployment.public_requested.is_not(None))):
                            try:
                                self.suspend(row)
                            except DockerError:
                                clean = False
                except SQLAlchemyError:
                    clean = False
                if clean and shutdown_marker and shutdown_marker.exists():
                    shutdown_marker.with_suffix(".tunnels-done").touch()

        worker = Thread(target=work, name="stackpilot-public-tunnels", daemon=True)
        worker.start()
        return stop, worker

    def check(self, identifier, previous, url, origin, path, operations):
        reachable = verify_public(url, origin, path)
        with operations:
            if self.states.get(identifier) is not previous:
                return
            now = time.monotonic()
            if reachable:
                started = previous.started_at if now - previous.began < HEALTH_FRESHNESS else None
                self.record(identifier, replace(
                    previous, status="verified", detail="The public HTTPS check passed.", url=url,
                    started_at=started or datetime.now(timezone.utc), began=now,
                ))
            elif now - previous.began >= VERIFY_TIMEOUT:
                self.failed(identifier, "PUBLIC_CHECK_FAILED")
            else:
                self.record(identifier, replace(previous, status="verifying", url=None, started_at=None,
                                                detail="Waiting for the public HTTPS check."))


public_tunnels = PublicTunnels()
