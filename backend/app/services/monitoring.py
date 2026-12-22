"""Bounded Docker sampling and evidence-based incident detection."""

from contextlib import nullcontext
from datetime import datetime, timezone
import logging
import re
import socket
from threading import Event, Thread
import time
from typing import Literal

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete, or_, select, text

from app.db.deployments import Deployment, RETIREMENT_PENDING
from app.db.monitoring import Incident, IncidentEvent, MetricSample, MonitoringConfig
from app.services.local_docker import DockerError, LocalDocker, clean_log

logger = logging.getLogger(__name__)
METRICS = ("cpu_percent", "memory_bytes", "memory_percent", "network_rx_bytes", "network_tx_bytes",
           "disk_read_bytes", "disk_write_bytes", "response_ms")
RETENTION_SECONDS = 7 * 86400
MAX_SAMPLES = 200_000
SAMPLED_STATES = {"running", "exited", "failed"}


def runtime_sample_cutoff(deployment):
    return int(deployment.updated_at.replace(tzinfo=timezone.utc).timestamp())


class MonitorSettings(BaseModel):
    interval: int = Field(10, ge=10, le=300)
    timeout: float = Field(2, ge=0.25, le=5)
    mode: Literal["http", "tcp", "docker"] = "http"
    path: str = Field("/", max_length=256)
    failures: int = Field(3, ge=1, le=10)
    startup_grace: int = Field(45, ge=0, le=300)
    cpu_percent: float = Field(85, ge=1, le=100)
    memory_percent: float = Field(90, ge=1, le=100)
    slow_ms: int = Field(1000, ge=50, le=5000)
    cooldown: int = Field(300, ge=30, le=86400)

    @field_validator("path")
    @classmethod
    def local_path(cls, value):
        if not re.fullmatch(r"/(?!/)[a-zA-Z0-9._~/%+\-]*", value):
            raise ValueError("Enter a local HTTP request path.")
        return value


def byte_value(value):
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([kKMGTP]?i?B)", value.strip())
    if not match:
        return None
    number, unit = match.groups()
    power = "BKMGTP".index(unit[0].upper())
    return round(float(number) * (1024 if "i" in unit else 1000) ** power)


def measured_stats(raw):
    sample = dict.fromkeys(METRICS)
    sample["memory_limit_bytes"] = None
    if not raw:
        return sample
    for field, names in (("MemUsage", ("memory_bytes", "memory_limit_bytes")),
                         ("NetIO", ("network_rx_bytes", "network_tx_bytes")),
                         ("BlockIO", ("disk_read_bytes", "disk_write_bytes"))):
        values = raw.get(field, "").split("/")
        if len(values) == 2:
            sample.update(zip(names, map(byte_value, values)))
    if sample["memory_limit_bytes"] == 0:
        # Docker prints zeroed stats when a container stops between inspect and stats.
        return dict.fromkeys((*METRICS, "memory_limit_bytes"))
    cpu = re.fullmatch(r"(\d+(?:\.\d+)?)%", raw.get("CPUPerc", ""))
    if cpu:
        sample["cpu_percent"] = float(cpu[1])
    if sample["memory_limit_bytes"] and sample["memory_bytes"] is not None:
        sample["memory_percent"] = 100 * sample["memory_bytes"] / sample["memory_limit_bytes"]
    return sample


def check_endpoint(port, settings):
    now = time.monotonic()
    code = None
    if type(port) is not int or not 1 <= port <= 65535:
        return False, None, None
    try:
        if settings.mode == "tcp":
            with socket.create_connection(("127.0.0.1", port), timeout=settings.timeout):
                pass
            ok = True
        else:
            with socket.create_connection(("127.0.0.1", port), timeout=settings.timeout) as connection:
                deadline = now + settings.timeout
                connection.sendall(f"GET {settings.path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode("ascii"))
                header = bytearray()
                while len(header) < 1024 and b"\r\n" not in header:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError
                    connection.settimeout(remaining)
                    chunk = connection.recv(256)
                    if not chunk:
                        break
                    header.extend(chunk)
                line, separator, _ = header.partition(b"\r\n")
                status = re.fullmatch(rb"HTTP/1\.[01] (\d{3})(?: [^\r\n]*)?", line) if separator else None
                code = int(status[1]) if status else None
                ok = code is not None and 200 <= code < 300
    except OSError:
        ok = False
    return ok, round((time.monotonic() - now) * 1000, 2), code


def snapshot(row, config, previous):
    sample = measured_stats(None)
    sample.update(state=row.status, health="unknown", docker_available=None, checked=False)
    if not row.container_id or row.status not in {"running", "exited"}:
        sample["health"] = "stopped" if row.status in {"stopped", "removed", "removing"} else "starting" if row.status in {"queued", "building", "starting"} else "unknown"
        return sample
    try:
        state, port, restarts, stats = LocalDocker(row.id).monitor(row.container_id, row.app_port)
    except (DockerError, ValueError, KeyError, IndexError) as exc:
        sample.update(docker_available=False, docker_error=getattr(exc, "code", "DOCKER_DATA_INVALID"))
        return sample
    sample.update(measured_stats(stats))
    sample.update(docker_available=True, state=state["Status"], exit_code=state.get("ExitCode"),
                  oom_killed=state.get("OOMKilled"), restart_count=restarts,
                  docker_health=(state.get("Health") or {}).get("Status"))
    if not state["Running"]:
        sample["health"] = "unhealthy" if state["Status"] in {"exited", "dead"} else "starting"
        return sample
    started = state.get("StartedAt")
    if started:
        sample["uptime_seconds"] = max(0, int(time.time() - datetime.fromisoformat(started).timestamp()))
    if config.mode == "docker":
        if sample["docker_health"] not in {"healthy", "unhealthy"}:
            sample["health"] = "starting" if sample["docker_health"] == "starting" else "unknown"
            return sample
        ok = sample["docker_health"] == "healthy"
    else:
        ok, elapsed, status = check_endpoint(port, config)
        sample.update(probe_duration_ms=elapsed, http_status=status, response_ms=elapsed if ok or status is not None else None)
    stamp = int(time.time())
    success_count = (previous.get("success_count", 0) + 1) if ok else 0
    failure_count = (previous.get("failure_count", 0) + 1) if not ok else 0
    if ok:
        health = "healthy"
    elif (sample.get("uptime_seconds") or 0) < config.startup_grace:
        health = "starting"
        failure_count = 0
    else:
        health = "unhealthy" if failure_count >= config.failures else "degraded"
    sample.update(health=health, checked=True, success_count=success_count, failure_count=failure_count,
                  last_success_at=stamp if ok else previous.get("last_success_at"),
                  last_failure_at=stamp if not ok else previous.get("last_failure_at"))
    return sample


def findings(deployment, sample, recent, config):
    issues = {}

    def issue(category, title, evidence, action, severity="warning", confidence="confirmed"):
        issues[category] = (severity, {"title": title, "evidence": evidence, "recommendation": action,
                                      "confidence": confidence})

    if deployment.status == "failed" and deployment.error_code:
        build_tail = clean_log(deployment.build_log)[-1500:]
        runtime_tail = clean_log(deployment.runtime_log or "")[-1500:]
        if "no matching distribution" in build_tail.lower() or "npm error code eresolve" in build_tail.lower():
            issue("dependency", "Dependency installation failed", build_tail, "Review the pinned dependencies and lockfile.", "error")
        elif deployment.error_code == "DOCKER_BUILD_TIMEOUT":
            issue("build-timeout", "Docker image build exceeded its deadline", deployment.error_code,
                  "Review build output for dependency or Docker availability issues.", "error")
        elif deployment.error_code == "DOCKER_PORT_CONFLICT":
            issue("port", "Docker reported an occupied local port", deployment.error_code,
                  "Review active local listeners and retry the deployment.", "error")
        elif deployment.error_code == "APP_START_TIMEOUT":
            issue("startup", "The application did not answer before the startup deadline", deployment.error_code,
                  "Review the startup command, runtime logs and application port.", "error")
        elif "could not import module" in runtime_tail.lower() or "cannot find module" in runtime_tail.lower():
            issue("entrypoint", "The application could not load a module during startup", runtime_tail,
                  "Verify the reviewed entry point and the referenced files or dependencies.", "error", "probable")
        else:
            issue("deployment", "Deployment failed", deployment.error_code,
                  "Review the build and runtime logs to identify the failure.", "error", "probable")
        return issues
    if sample.get("docker_available") is False:
        issue("docker", "Docker telemetry unavailable", sample["docker_error"], "Check Docker Desktop status.")
        return issues
    if sample.get("oom_killed"):
        issue("oom", "Docker recorded an out-of-memory termination", "OOMKilled=true",
              "Inspect application memory use and the approved memory limit.", "error")
    elif sample.get("state") in {"exited", "dead"} and deployment.status != "stopped":
        issue("exit", "Docker container exited", f"Exit code: {sample.get('exit_code')}",
              "Review the runtime logs around the exit.", "error")
    if sample.get("checked") and sample["health"] == "unhealthy":
        response = f"HTTP {sample['http_status']}" if sample.get("http_status") else f"{config.mode.upper()} probe failed"
        issue("health", "Repeated application health check failures", f"{sample['failure_count']} successive failures. Latest evidence: {response}.",
              "Review the selected health check, application configuration and runtime logs.", "error")
    for field, code, threshold, title, recommendation in (
        ("cpu_percent", "cpu", config.cpu_percent, "Sustained CPU utilization", "Inspect the application's hottest paths."),
        ("memory_percent", "memory", config.memory_percent, "Sustained memory utilization", "Compare memory usage with the verified container limit."),
        ("response_ms", "slow", config.slow_ms, "Sustained slow health responses", "Review logs and response timing for the health endpoint."),
    ):
        values = [item.get(field) for item in [sample, *recent[:2]]]
        if sample.get("state") == "running" and len(values) == 3 and all(value is not None and value >= threshold for value in values):
            issue(code, title, f"Three measurements at or above {threshold:g}: {values}", recommendation)
    counts = [item.get("restart_count") for item in [sample, *recent[:2]]]
    if len(counts) == 3 and all(count is not None for count in counts) and counts[0] - counts[-1] >= 2:
        issue("restarts", "Docker restart count increased repeatedly", f"Restart counts, newest first: {counts}",
              "Review container exit and startup logs.", "error")
    return issues


def record_incidents(db, deployment, sample, recent, config, now):
    active = {row.category: row for row in db.scalars(select(Incident).where(
        Incident.deployment_id == deployment.id,
        or_(Incident.resolved_at.is_(None), Incident.diagnosis["awaiting_recovery"].as_boolean().is_(True))))}
    issues = findings(deployment, sample, recent, config)
    for category, (severity, details) in issues.items():
        if category in active:
            active[category].last_seen_at = now
            active[category].diagnosis = {**active[category].diagnosis, **details}
            continue
        prior = db.scalar(select(Incident.resolved_at).where(Incident.deployment_id == deployment.id,
            Incident.category == category, Incident.resolved_at.is_not(None)).order_by(Incident.resolved_at.desc()).limit(1))
        incident = Incident(deployment_id=deployment.id, category=category, severity=severity, state="open",
                            diagnosis=details, detected_at=now, last_seen_at=now)
        db.add(incident)
        db.flush()
        db.add(IncidentEvent(incident_id=incident.id, occurred_at=now, action="open",
                             notify=prior is None or now - prior >= config.cooldown))
    for category, incident in active.items():
        if category in issues or sample.get("docker_available") is not True:
            continue
        good = sample["health"] == "healthy" and sample.get("success_count", 0) >= config.failures
        thresholds = {"cpu": ("cpu_percent", config.cpu_percent), "memory": ("memory_percent", config.memory_percent),
                      "slow": ("response_ms", config.slow_ms)}
        if category in thresholds:
            field, threshold = thresholds[category]
            values = [point.get(field) for point in [sample, *recent[:2]]]
            recovered = len(values) == 3 and all(value is not None and value < threshold for value in values)
        elif category == "restarts":
            counts = [point.get("restart_count") for point in [sample, *recent[:2]]]
            recovered = len(counts) == 3 and counts[0] is not None and counts.count(counts[0]) == 3
        else:
            recovered = category == "docker" or (good and category in {"exit", "oom", "health"})
        if recovered:
            incident.state, incident.resolved_at = "resolved", incident.resolved_at or now
            if incident.diagnosis.get("awaiting_recovery"):
                incident.diagnosis = {**incident.diagnosis, "awaiting_recovery": False}
            db.add(IncidentEvent(incident_id=incident.id, occurred_at=now, action="recovered", notify=True))


class Collector:
    def __init__(self, factory, shutdown_marker=None, retention=RETENTION_SECONDS, *, reconcile_stop=None, write_guard=None):
        self.factory = factory
        self.shutdown_marker = shutdown_marker
        self.retention = retention
        self.reconcile_stop = reconcile_stop
        self.write_guard = write_guard
        self.stop = Event()
        self.thread = Thread(target=self.run, name="stackpilot-monitor", daemon=True)
        self.due = {}
        self.last_prune = 0

    def run(self):
        while not self.should_stop():
            try:
                self.collect()
            except Exception as exc:
                logger.warning("Monitoring pass failed (%s)", type(exc).__name__)
            self.stop.wait(2)
        if self.shutdown_marker and self.shutdown_marker.exists():
            self.shutdown_marker.with_suffix(".done").touch()

    def should_stop(self):
        return self.stop.is_set() or (self.shutdown_marker is not None and self.shutdown_marker.exists())

    def collect(self):
        now = int(time.time())
        states = SAMPLED_STATES | {"stopping"} if self.reconcile_stop else SAMPLED_STATES
        with self.factory() as db:
            rows = db.execute(select(Deployment, MonitoringConfig).outerjoin(MonitoringConfig).where(
                Deployment.status.in_(states)).limit(1000)).all()
            due = sorted((pair for pair in rows if self.due.get((pair[0].id, pair[0].status), 0) <= now),
                         key=lambda pair: self.due.get((pair[0].id, pair[0].status), 0))[:6]
            work = [(row.id, row.status, row.error_code, MonitorSettings.model_validate(config.values) if config else MonitorSettings())
                    for row, config in due]
            keys = {(row.id, row.status) for row, _ in rows}
            self.due = {key: due_at for key, due_at in self.due.items() if key in keys}
        for deployment_id, status, error_code, config in work:
            if self.should_stop():
                return
            key = deployment_id, status
            if status == "stopping":
                self.due[key] = int(time.time()) + 5
                with self.factory() as db:
                    self.reconcile_stop(db, deployment_id)
                continue
            self.due[key] = int(time.time()) + config.interval
            if self.reconcile_stop and status == "running" and error_code == RETIREMENT_PENDING:
                with self.factory() as db:
                    self.reconcile_stop(db, deployment_id)
            with self.factory() as db:
                row = db.get(Deployment, deployment_id)
                if not row or row.status != status:
                    continue
                history = select(MetricSample.data).where(MetricSample.deployment_id == row.id)
                if row.status == "running":
                    history = history.where(MetricSample.sampled_at > runtime_sample_cutoff(row))
                recent = list(db.scalars(history.order_by(MetricSample.sampled_at.desc(), MetricSample.id.desc()).limit(2)))
                state = row.status, row.container_id, row.updated_at
                db.expunge(row)
            sample = snapshot(row, config, recent[0] if recent else {})
            with (self.write_guard() if self.write_guard else nullcontext(True)) as acquired, self.factory() as db:
                if not acquired:
                    continue
                # Read and write under the same SQLite writer lock. A stop
                # cannot commit between this state check and the incident write.
                db.execute(text("BEGIN IMMEDIATE"))
                current = db.get(Deployment, deployment_id)
                if not current or (current.status, current.container_id, current.updated_at) != state:
                    continue
                finished = int(time.time())
                if current.status != "failed" or not recent:
                    db.add(MetricSample(deployment_id=deployment_id, sampled_at=finished, data=sample))
                record_incidents(db, current, sample, recent, config, finished)
                db.commit()
                if current.status == "failed":
                    self.due[key] = finished + 300
        if now - self.last_prune >= 60:
            with self.factory() as db:
                expired = select(MetricSample.id).where(MetricSample.sampled_at < now - self.retention).limit(2000)
                overflow = select(MetricSample.id).order_by(MetricSample.id.desc()).offset(MAX_SAMPLES).limit(2000)
                db.execute(delete(MetricSample).where(MetricSample.id.in_(expired)))
                db.execute(delete(MetricSample).where(MetricSample.id.in_(overflow)))
                db.commit()
            self.last_prune = now
