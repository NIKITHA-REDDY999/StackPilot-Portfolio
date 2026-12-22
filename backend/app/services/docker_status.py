"""Read-only status for the local Windows Docker Engine."""

import os
from pathlib import Path
import re
import subprocess

LOCAL_PIPE = "npipe:////./pipe/docker_engine"
VERSION = re.compile(r"[0-9][0-9A-Za-z.+-]{0,63}")


def docker_status() -> dict[str, str | None]:
    # Use Docker Desktop's installed CLI and a fixed pipe. CLI context, SSH,
    # PATH lookup and custom endpoints are outside the platform boundary.
    cli = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / (
        "Docker/Docker/resources/bin/docker.exe"
    )
    if os.name != "nt" or not cli.is_file():
        return {"status": "not_installed", "version": None}

    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("DOCKER_")}
    try:
        result = subprocess.run(
            [str(cli), "--host", LOCAL_PIPE, "version", "--format", "{{.Server.Version}}"],
            env=env, capture_output=True, text=True, timeout=3, check=False,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return {"status": "unavailable", "version": None}
    version = result.stdout.strip()
    if result.returncode or not VERSION.fullmatch(version):
        return {"status": "unavailable", "version": None}
    return {"status": "available", "version": version}
