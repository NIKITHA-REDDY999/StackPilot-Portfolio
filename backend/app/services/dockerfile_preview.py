"""Generate a read-only Dockerfile proposal from a narrow plan allowlist."""

import json


IGNORE = """.git
**/.git
.env*
**/.env*
**/.npmrc
**/.pypirc
**/.ssh
**/*.pem
**/*.key
**/*.pfx
**/node_modules
**/.venv
**/venv
**/__pycache__
**/.next
**/dist
**/build
Dockerfile
.dockerignore
"""

PYTHON_RANGES = {"3.12", "3.12.*", ">=3.12", "~=3.12", ">=3.12,<3.13"}
NODE_RANGES = {"22", "22.x", ">=22", "^22", ">=22<23"}


def dockerfile_proposal(plan: dict) -> str | None:
    """Render only fixed, known commands and ports from server-generated plans."""
    port = plan.get("container_port")
    if plan.get("blockers") or type(port) is not int or not 1024 <= port <= 65535:
        return None

    runtime = (plan.get("runtime_requirement") or "").replace(" ", "")
    framework = plan.get("framework")
    start = plan.get("start_command")
    data_dir = plan.get("persistent_data_dir") == "/stackpilot-data"
    if framework in {"FastAPI", "Flask"} and runtime in PYTHON_RANGES:
        installers = {
            "FastAPI": lambda module: ["uvicorn", f"{module}:app", "--host", "0.0.0.0", "--port", "8000"],
            "Flask": lambda module: ["flask", "--app", f"{module}:app", "run", "--host", "0.0.0.0", "--port", "5000"],
        }
        allowed_port = 8000 if framework == "FastAPI" else 5000
        if (port != allowed_port or start not in [installers[framework](m) for m in ("main", "app")]
                or plan.get("install_command") != ["python", "-m", "pip", "install", "-r", "requirements.txt"]):
            return None
        steps = [
            "FROM python:3.12-slim", "ENV PYTHONUNBUFFERED=1", "ENV PYTHONDONTWRITEBYTECODE=1",
            "RUN useradd --uid 10001 --create-home appuser && install -d -o appuser /app"
            + (" /stackpilot-data" if data_dir else ""),
            "WORKDIR /app", "COPY --chown=10001:10001 requirements.txt ./",
            "USER 10001:10001", "RUN python -m venv /app/.venv",
            'ENV PATH="/app/.venv/bin:$PATH"',
            "RUN python -m pip install --no-cache-dir -r requirements.txt",
            "COPY --chown=10001:10001 . .",
        ]
    elif framework in {"Express", "Next.js"} and runtime in NODE_RANGES:
        build = plan.get("build_command")
        if (start != ["npm", "run", "start"] or plan.get("install_command") != ["npm", "ci"]
                or build not in (None, ["npm", "run", "build"]) or (framework == "Next.js" and not build)):
            return None
        steps = [
            "FROM node:22-bookworm-slim", "WORKDIR /app",
            "RUN " + ("install -d -o node /stackpilot-data && " if data_dir else "") + "chown node:node /app",
            "COPY --chown=node:node . .", "USER node", "RUN npm ci",
        ]
        if build:
            steps.append("RUN npm run build")
        steps += ["ENV NODE_ENV=production", f"ENV PORT={port}"]
    else:
        return None

    if data_dir:
        steps.append("ENV STACKPILOT_APP_DATA_DIR=/stackpilot-data")
    return "\n".join([*steps, f"EXPOSE {port}", "CMD " + json.dumps(start), ""])
