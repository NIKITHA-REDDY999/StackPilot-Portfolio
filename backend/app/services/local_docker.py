"""Fixed-command adapter for Docker Desktop's local Windows named pipe."""

from collections import deque
from contextlib import ExitStack
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import tempfile
from threading import Event, Thread
import time

from app.config import settings
from app.core.security import redact
from app.services.docker_status import LOCAL_PIPE

LABEL = "io.stackpilot.deployment"
BUILD_LABEL = "io.stackpilot.build"
CONTAINER_LABEL = "io.stackpilot.container"
DATA_LABEL = "io.stackpilot.project-data"
COPY_LABEL = "io.stackpilot.data-copy"
STARTUP_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
MAX_OUTPUT = 64 * 1024
NETWORK_CREATE_TIMEOUT = 60
logger = logging.getLogger(__name__)


class DockerError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def clean_log(value: str) -> str:
    value = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", value)
    value = "".join(char for char in value if char.isprintable() or char in "\r\n\t")
    return redact(value, MAX_OUTPUT)


class LocalDocker:
    def __init__(self, deployment_id: str):
        if not re.fullmatch(r"[a-f0-9]{32}", deployment_id):
            raise ValueError("Invalid deployment identifier")
        self.id = deployment_id
        self.name = f"stackpilot-{deployment_id}"
        self.tag = self.name + ":latest"
        self.build_network = self.name + "-build"
        self.network = self.name + "-run"
        self.label = f"{LABEL}={deployment_id}"
        self.cli = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Docker/Docker/resources/bin/docker.exe"

    def run(self, *args, timeout=15, context=None, cancel=None, update=None):
        if not self.cli.is_file() or os.name != "nt":
            raise DockerError("DOCKER_UNAVAILABLE")
        environment = {k: v for k, v in os.environ.items() if not k.upper().startswith("DOCKER_")}
        environment["DOCKER_BUILDKIT"] = "0"
        chunks: deque[bytes] = deque(maxlen=32)
        with ExitStack() as stack:
            # Docker CLI proxy defaults can otherwise inject host credentials
            # into a build or container through the user's Docker configuration.
            config = stack.enter_context(tempfile.TemporaryDirectory(dir=settings.data_dir))
            input_file = subprocess.DEVNULL
            if context is not None:
                input_file = stack.enter_context(tempfile.TemporaryFile(dir=settings.data_dir))
                input_file.write(context)
                input_file.seek(0)
            try:
                process = subprocess.Popen(
                    [str(self.cli), "--config", config, "--host", LOCAL_PIPE, *args], env=environment,
                    cwd=settings.data_dir, stdin=input_file, stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, creationflags=STARTUP_FLAGS,
                )
            except OSError as exc:
                raise DockerError("DOCKER_UNAVAILABLE") from exc

            def drain():
                if update:
                    while line := process.stdout.readline(1984):
                        if len(line) == 1984 and not line.endswith(b"\n"):
                            while part := process.stdout.readline(1984):
                                if part.endswith(b"\n"):
                                    break
                            line = b"[overlong build log line omitted]\n"
                        stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").encode("ascii")
                        chunks.append(stamp + b" " + line)
                    return
                while chunk := process.stdout.read1(2048):
                    chunks.append(chunk)

            reader = Thread(target=drain, daemon=True)
            reader.start()
            deadline = time.monotonic() + timeout
            next_update = 0
            try:
                while process.poll() is None:
                    if cancel and cancel.is_set():
                        raise DockerError("CANCELLED")
                    if time.monotonic() >= deadline:
                        action = args[:2] if args[0] in {"network", "container", "image"} else args[:1]
                        logger.warning("Docker %s timed out after %ds for deployment %s", " ".join(action), timeout, self.id)
                        raise DockerError("DOCKER_BUILD_TIMEOUT" if args[0] == "build" else "DOCKER_TIMEOUT")
                    if update and time.monotonic() >= next_update:
                        update(clean_log(b"".join(chunks.copy()).decode(errors="replace")))
                        next_update = time.monotonic() + 1
                    time.sleep(0.1)
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
                reader.join()
                process.stdout.close()
                if update:
                    update(clean_log(b"".join(chunks).decode(errors="replace")))
            output = b"".join(chunks).decode(errors="replace").strip()
        if process.returncode:
            diagnostic = output.lower()
            if args[:2] in {("container", "start"), ("container", "create")} and (
                    "port is already allocated" in diagnostic or "address already in use" in diagnostic):
                raise DockerError("DOCKER_PORT_CONFLICT")
            unavailable = ("failed to connect" in diagnostic or "error during connect" in diagnostic
                           or "internal server error for api route" in diagnostic
                           or "cannot connect to the docker daemon" in diagnostic
                           or "the system cannot find the file specified" in diagnostic)
            raise DockerError("DOCKER_UNAVAILABLE" if unavailable else "DOCKER_COMMAND_FAILED")
        return output

    def check(self):
        if self.run("version", "--format", "{{.Server.Os}}", timeout=8) != "linux":
            raise DockerError("DOCKER_LINUX_REQUIRED")

    def _labeled(self, kind, label):
        args = ["ls", "--no-trunc", "--filter", f"label={label}", "--format", "{{.ID}}"]
        if kind in ("container", "image"):
            args.append("--all")
        result = self.run(kind, *args)
        lines = result.splitlines()
        if any(not re.fullmatch(r"(?:sha256:)?[a-f0-9]{64}", line) for line in lines):
            raise DockerError("DOCKER_OUTPUT_INVALID")
        return list(dict.fromkeys(lines))

    def _owned(self, kind):
        if kind == "container":
            return [item for item in self._labeled(kind, f"{CONTAINER_LABEL}={self.id}")
                    if self._metadata(kind, item, "{{.Name}}") == "/" + self.name]
        if kind == "image":
            return list(dict.fromkeys(self._labeled(kind, self.label) +
                                      self._labeled(kind, f"{BUILD_LABEL}={self.id}")))
        return self._labeled(kind, self.label)

    def _metadata(self, kind, item, template):
        return self.run(kind, "inspect", "--format", template, item)

    def require_owned(self, kind, item):
        if item not in self._owned(kind):
            raise DockerError("DOCKER_RESOURCE_MISSING")
        return item

    def create_network(self, name, cancel=None):
        try:
            self.run("network", "create", "--driver", "bridge", "--label", self.label, name,
                     timeout=NETWORK_CREATE_TIMEOUT, cancel=cancel)
        except DockerError as exc:
            if exc.code != "DOCKER_TIMEOUT":
                raise
            # A timed-out client may have lost the response to a completed create.
            for network in self._owned("network"):
                if self._metadata("network", network, "{{.Name}} {{.Driver}}") == f"{name} bridge":
                    return
            raise

    def build(self, context, cancel: Event, update):
        self.check()
        self.create_network(self.build_network, cancel)
        self.run("build", "--network", self.build_network, "--force-rm", "--no-cache",
                 "--memory", "1g", "--memory-swap", "1g", "--cpu-period", "100000",
                 "--cpu-quota", "100000", "--tag", self.tag, "-", context=context,
                 cancel=cancel, update=update, timeout=600)
        self.remove_networks(self.build_network)
        image = self._metadata("image", self.tag, "{{.Id}}")
        return self.require_owned("image", image)

    def volume_name(self, project_id, revision=None):
        if not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", project_id):
            raise DockerError("DOCKER_OUTPUT_INVALID")
        if revision is not None and not re.fullmatch(r"[a-f0-9]{32}", revision):
            raise DockerError("DOCKER_OUTPUT_INVALID")
        return f"stackpilot-data-{project_id}" + (f"-{revision}" if revision else "")

    def data_volume(self, project_id, revision=None, *, create=True):
        name = self.volume_name(project_id, revision)
        if create:
            self.run("volume", "create", "--driver", "local", "--label", f"{DATA_LABEL}={project_id}", name)
        metadata = json.loads(self.run("volume", "inspect", "--format", "{{json .}}", name))
        if (metadata.get("Driver") != "local" or metadata.get("Options")
                or (metadata.get("Labels") or {}).get(DATA_LABEL) != project_id):
            raise DockerError("PROJECT_DATA_VOLUME_NOT_OWNED")
        return name

    def remove_copy_helper(self):
        for item in self._labeled("container", f"{COPY_LABEL}={self.id}"):
            if self._metadata("container", item, "{{.Name}}") == f"/{self.name}-data-copy":
                self.run("container", "rm", "-f", item)

    def copy_data(self, project_id, previous_revision, language, cancel):
        source = self.data_volume(project_id, previous_revision, create=False)
        target = self.data_volume(project_id, self.id)
        base = {"Python": "docker.io/library/python:3.12-slim",
                "Node.js": "docker.io/library/node:22-bookworm-slim"}.get(language)
        if not base:
            raise DockerError("PROJECT_DATA_COPY_UNSUPPORTED")
        try:
            self.run(
                "container", "run", "--rm", "--pull=never", "--name", f"{self.name}-data-copy",
                "--label", f"{COPY_LABEL}={self.id}", "--network", "none", "--read-only",
                "--cap-drop", "ALL", "--cap-add", "DAC_OVERRIDE", "--cap-add", "CHOWN", "--cap-add", "FOWNER",
                "--security-opt", "no-new-privileges:true", "--memory", "128m", "--cpus", "0.5", "--pids-limit", "32",
                "--mount", f"type=volume,source={source},target=/source,readonly",
                "--mount", f"type=volume,source={target},target=/target",
                "--entrypoint", "/bin/cp", base, "-a", "--", "/source/.", "/target/",
                timeout=120, cancel=cancel,
            )
        finally:
            self.remove_copy_helper()

    def remove_data_copy(self, project_id):
        if self.saved_volume_exists(project_id, self.id):
            name = self.data_volume(project_id, self.id, create=False)
            self.run("volume", "rm", name)

    def saved_volume_exists(self, project_id, revision):
        name = self.volume_name(project_id, revision)
        found = self.run("volume", "ls", "--filter", f"label={DATA_LABEL}={project_id}", "--format", "{{.Name}}")
        return name in found.splitlines()

    def create(self, image, port, project_id, revision=None):
        self.require_owned("image", image)
        mount = []
        if project_id:
            volume = self.data_volume(project_id, revision)
            mount = ["--mount", f"type=volume,source={volume},target=/stackpilot-data"]
        self.create_network(self.network)
        container = self.run(
            "container", "create", "--name", self.name, "--label", f"{CONTAINER_LABEL}={self.id}",
            "--network", self.network, "--memory", "512m", "--memory-swap", "512m",
            "--cpus", "1", "--pids-limit", "256", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges:true", "--init", "--log-driver", "local",
            "--log-opt", "max-size=1m", "--log-opt", "max-file=2",
            *mount,
            "--publish", f"127.0.0.1::{port}/tcp", image,
        )
        return self.require_owned("container", container)

    def info(self, container, app_port):
        self.require_owned("container", container)
        state = json.loads(self._metadata("container", container, "{{json .State.Status}}"))
        bindings = json.loads(self._metadata("container", container, "{{json .NetworkSettings.Ports}}")) or {}
        port = next((int(item["HostPort"]) for item in bindings.get(f"{app_port}/tcp") or []
                     if item["HostIp"] == "127.0.0.1"), None)
        return state, port

    def container_exists(self, container):
        """Distinguish a removed container from one that no longer passes ownership checks."""
        if not re.fullmatch(r"[a-f0-9]{64}", container):
            raise DockerError("DOCKER_OUTPUT_INVALID")
        result = self.run("container", "ls", "--all", "--no-trunc", "--filter", f"id={container}", "--format", "{{.ID}}")
        if result not in {"", container}:
            raise DockerError("DOCKER_OUTPUT_INVALID")
        return bool(result)

    def control(self, action, container):
        if action not in {"start", "stop", "restart"}:
            raise ValueError("Unsupported lifecycle action")
        self.require_owned("container", container)
        self.run("container", action, container, timeout=40)

    def logs(self, container):
        self.require_owned("container", container)
        return clean_log(self.run("container", "logs", "--tail", "150", "--timestamps", container))

    def usage(self, container):
        self.require_owned("container", container)
        raw = json.loads(self.run("stats", "--no-stream", "--format", "{{json .}}", container))
        return {"cpu": raw["CPUPerc"], "memory": raw["MemUsage"]}

    def monitor(self, container, app_port):
        self.require_owned("container", container)
        raw = self._metadata(
            "container", container, "{{json .State}}\n{{json .NetworkSettings.Ports}}\n{{.RestartCount}}",
        ).splitlines()
        state = json.loads(raw[0])
        ports = json.loads(raw[1]) or {}
        port = next((int(item["HostPort"]) for item in ports.get(f"{app_port}/tcp") or []
                     if item["HostIp"] == "127.0.0.1"), None)
        stats = None
        if state["Running"]:
            try:
                stats = json.loads(self.run("stats", "--no-stream", "--format", "{{json .}}", container, timeout=8))
            except (DockerError, ValueError):
                pass
        return state, port, int(raw[2]), stats

    def remove_networks(self, name=None):
        for network in self._owned("network"):
            if name is None or self._metadata("network", network, "{{.Name}}") == name:
                self.run("network", "rm", network)

    def cleanup(self):
        # The label is applied before the first RUN, including the limits probe.
        # Remove the final tag first, then untagged, owned intermediate layers.
        for container in self._owned("container"):
            self.run("container", "rm", "-f", container)
        self.remove_copy_helper()
        for container in self._labeled("container", f"{BUILD_LABEL}={self.id}"):
            if self._metadata("container", container, "{{.HostConfig.NetworkMode}}") == self.build_network:
                self.run("container", "rm", "-f", container)
        self.remove_networks()
        for _ in range(24):
            owned = self._owned("image")
            if not owned:
                return
            for image in owned:
                tags = json.loads(self._metadata("image", image, "{{json .RepoTags}}")) or []
                if any(tag != self.tag for tag in tags):
                    raise DockerError("DOCKER_RESOURCE_RETAGGED")
                try:
                    self.run("image", "rm", "--no-prune", tags[0] if tags else image)
                except DockerError as exc:
                    if exc.code != "DOCKER_COMMAND_FAILED":
                        raise
            if set(self._owned("image")) == set(owned):
                break
        if self._owned("image"):
            raise DockerError("DOCKER_CLEANUP_PENDING")
