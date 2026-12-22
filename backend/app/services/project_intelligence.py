"""Bounded static inspection and deterministic readiness checks."""

import ast
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import time
import tomllib

from app.services.project_files import UnsafePath, checked_path, is_link, read_project_file

MAX_ENTRIES = 2000
MAX_FILE_BYTES = 200_000
MAX_TOTAL_BYTES = 8_000_000
MAX_DEPTH = 8
MAX_SCAN_SECONDS = 3
SKIP = {".git", "node_modules", ".venv", "venv", "__pycache__", ".next", "dist", "build",
        ".cache", ".pytest_cache", "coverage", ".aws", ".ssh", ".gnupg"}
TEMPLATES = {".env.example", ".env.sample", ".env.template"}
MANIFESTS = {"package.json", "requirements.txt", "pyproject.toml", "Pipfile"}
LOCKS = {"package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "Pipfile.lock"}
COMPOSE = {"compose.yml", "compose.yaml", "docker-compose.yml", "docker-compose.yaml"}
SOURCE = {".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}
ENV_RE = re.compile(
    r"""(?:\bprocess\.env\.|\b(?:os\.)?(?:getenv|environ\.get)\(\s*['"]|\b(?:os\.)?environ\[\s*['"]|\bprocess\.env\[\s*['"])([A-Za-z_][A-Za-z0-9_]{0,79})\b"""
)
VERSION = re.compile(r"^(?=.{1,60}$)[vV0-9.xX*~^<>=!, |+-]+$")


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def score_checks(checks: list[dict]) -> tuple[int | None, int]:
    assessed = sum(check["weight"] for check in checks if check["status"] != "not_assessed")
    passed = sum(check["weight"] for check in checks if check["status"] == "pass")
    total = sum(check["weight"] for check in checks)
    return (round(100 * passed / assessed) if assessed else None,
            round(100 * assessed / total) if total else 0)


def _inspect(root: Path, *, hints: set[str] | None = None) -> tuple[set[str], dict[str, str], set[str], str, bool, bool]:
    present: set[str] = set()
    contents: dict[str, str] = {}
    env: set[str] = set()
    hashes: dict[str, str] = {}
    complete = True
    secret_risk = False
    deadline = time.monotonic() + MAX_SCAN_SECONDS
    count = 0
    total_bytes = 0
    pending = [(root, 0)]
    while pending:
        directory, depth = pending.pop()
        try:
            checked_path(directory)
            with os.scandir(directory) as entries:
                for entry in entries:
                    count += 1
                    if count > MAX_ENTRIES or time.monotonic() >= deadline:
                        return present, contents, env, "", False, secret_risk
                    name = entry.name
                    lowered = name.casefold()
                    if lowered in SKIP:
                        continue
                    info = entry.stat(follow_symlinks=False)
                    if is_link(info):
                        complete = False
                        continue
                    path = Path(entry.path)
                    if stat.S_ISDIR(info.st_mode):
                        if depth < MAX_DEPTH:
                            pending.append((path, depth + 1))
                        else:
                            complete = False
                        continue
                    if depth == 0:
                        present.add(name)
                    if lowered in TEMPLATES and depth == 0:
                        wanted = True
                    elif (lowered.startswith(".env") or lowered.endswith((".pem", ".key", ".pfx"))
                          or lowered in {"id_rsa", "id_ed25519", ".npmrc", ".pypirc"}):
                        secret_risk = True
                        continue
                    else:
                        wanted = path.suffix.lower() in SOURCE or (
                            depth == 0 and name in MANIFESTS | LOCKS | COMPOSE | {"Dockerfile"}
                        )
                    if not wanted:
                        continue
                    try:
                        data = read_project_file(path, root, MAX_FILE_BYTES)
                        total_bytes += len(data)
                        if total_bytes > MAX_TOTAL_BYTES:
                            return present, contents, env, "", False, secret_risk
                        if len(data) > MAX_FILE_BYTES:
                            complete = False
                            continue
                        text = data.decode("utf-8-sig")
                    except (UnsafePath, OSError, UnicodeError):
                        complete = False
                        continue
                    relative = path.relative_to(root).as_posix()
                    hashes[relative] = sha256(data).hexdigest()
                    if path.suffix.lower() in SOURCE:
                        env.update(ENV_RE.findall(text))
                        if hints is not None and re.search(
                            r"""(?m)^[ \t]*(?:import\s+sqlite3\b|from\s+sqlite3\s+import\b)|(?:require\(\s*|from\s+)['"]node:sqlite['"]""", text
                        ):
                            hints.add("SQLite import")
                    if depth == 0:
                        contents[name] = text
        except (UnsafePath, OSError):
            complete = False
    fingerprint = sha256(canonical_json([sorted(present), hashes, secret_risk]).encode()).hexdigest()
    return present, contents, env, fingerprint, complete, secret_risk


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _version(value: object) -> str | None:
    return value if isinstance(value, str) and VERSION.fullmatch(value) else None


def _python_entry(files: dict[str, str], framework: str | None) -> list[str] | None:
    factory = {"FastAPI": "FastAPI", "Flask": "Flask"}.get(framework)
    if factory is None:
        return None
    for module in ("main", "app"):
        try:
            tree = ast.parse(files.get(f"{module}.py", ""))
        except (SyntaxError, RecursionError, ValueError):
            continue
        for statement in tree.body:
            if (
                isinstance(statement, ast.Assign)
                and any(isinstance(target, ast.Name) and target.id == "app" for target in statement.targets)
                and isinstance(statement.value, ast.Call)
                and isinstance(statement.value.func, ast.Name)
                and statement.value.func.id == factory
            ):
                if framework == "FastAPI":
                    return ["uvicorn", f"{module}:app", "--host", "0.0.0.0", "--port", "8000"]
                return ["flask", "--app", f"{module}:app", "run", "--host", "0.0.0.0", "--port", "5000"]
    return None


def analyze(root: Path, *, hints: set[str] | None = None) -> tuple[dict, str]:
    present, files, env, fingerprint, complete, secret_risk = _inspect(root, hints=hints)
    node = "package.json" in present or any(Path(name).suffix in SOURCE - {".py"} for name in present)
    python = bool(present & (MANIFESTS - {"package.json"})) or any(name.endswith(".py") for name in present)
    language = "Node.js" if node and not python else "Python" if python and not node else None
    manifests = sorted(present & MANIFESTS)
    selected = next((name for name in ("package.json", "requirements.txt", "pyproject.toml", "Pipfile")
                     if name in manifests), None) if language else None
    parsed = None
    dependencies: set[str] = set()
    runtime = None
    scripts = {}
    if selected in files:
        try:
            if selected == "package.json":
                data = json.loads(files[selected])
                if not isinstance(data, dict):
                    raise ValueError
                scripts = _object(data.get("scripts"))
                for group in ("dependencies", "devDependencies", "optionalDependencies"):
                    dependencies.update(_object(data.get(group)))
                runtime = _version(_object(data.get("engines")).get("node"))
            elif selected == "requirements.txt":
                for line in files[selected].splitlines():
                    if match := re.match(r"^\s*([A-Za-z0-9][A-Za-z0-9_.-]*)\s*(?:[\[<>=!~;@#]|$)", line):
                        dependencies.add(match[1].lower())
                    elif line.strip() and not line.lstrip().startswith("#"):
                        raise ValueError
            else:
                data = tomllib.loads(files[selected])
                project = _object(data.get("project"))
                runtime = _version(project.get("requires-python") or _object(data.get("requires")).get("python_version"))
                dependencies.update(_object(data.get("packages")))
                for value in project.get("dependencies", []) if isinstance(project.get("dependencies"), list) else []:
                    if isinstance(value, str) and (match := re.match(r"[A-Za-z0-9_.-]+", value)):
                        dependencies.add(match[0].lower())
            parsed = True
        except (ValueError, RecursionError):
            parsed = False
    elif selected and complete:
        parsed = False
    if hints is not None and parsed:
        # Only known library names. Never copy arbitrary manifest values into chat.
        hints.update(dependencies & {
            "sqlite3", "better-sqlite3", "aiosqlite", "pg", "postgres", "psycopg", "psycopg2",
            "psycopg2-binary", "asyncpg", "mysql", "mysql2", "pymysql", "mongodb", "mongoose",
            "pymongo", "sqlalchemy", "prisma", "sequelize", "pydantic", "requests", "cors",
            "dotenv", "bcrypt", "redis", "httpx",
        })
    if language == "Python" and runtime is None and "pyproject.toml" in files:
        try:
            runtime = _version(_object(tomllib.loads(files["pyproject.toml"]).get("project")).get("requires-python"))
        except (ValueError, RecursionError):
            pass
    candidates = {"fastapi": "FastAPI", "flask": "Flask", "django": "Django"} if language == "Python" else {
        "next": "Next.js", "express": "Express", "react": "React"
    }
    frameworks = [label for key, label in candidates.items()
                  if key in dependencies and not (key == "react" and "next" in dependencies)]
    framework = frameworks[0] if len(frameworks) == 1 else None
    supported = framework in {"FastAPI", "Flask", "Express", "Next.js"}
    has_start = isinstance(scripts.get("start"), str) and bool(scripts["start"].strip())
    has_build = isinstance(scripts.get("build"), str) and bool(scripts["build"].strip())
    start = _python_entry(files, framework) if python else (["npm", "run", "start"] if has_start else None)
    dockerfile = files.get("Dockerfile", "")
    ports = set(re.findall(r"(?im)^EXPOSE\s+(\d{1,5})(?:/tcp)?\s*$", dockerfile))
    port_source = "Dockerfile EXPOSE" if ports else None
    if framework == "Express":
        source_ports = {port for name, text in files.items() if Path(name).suffix in SOURCE
                        for port in re.findall(r"(?m)^\s*app\.listen\(\s*(\d{1,5})\s*[,)]", text)}
        if source_ports:
            ports |= source_ports
            port_source = "Express listen call" if not port_source else "Dockerfile and Express listen call"
    port_conflict = len(ports) > 1
    port = next(iter(ports), None) if not port_conflict else None
    port = int(port) if port else None
    default_port = {"Next.js": 3000, "FastAPI": 8000, "Flask": 5000}.get(framework)
    port = port if ports else default_port
    if port is not None and not 1024 <= port <= 65535:
        port, port_conflict = None, True
    if python and start and port != default_port:
        port, port_conflict = None, True
    templates = sorted(present & TEMPLATES)
    declared = {match[1] for name in templates for match in
                re.finditer(r"(?m)^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]{0,79})\s*=", files.get(name, ""))}
    checks = []

    def check(code, weight, result, evidence, recommendation, severity="medium"):
        checks.append({"code": code, "weight": weight,
                       "status": "pass" if result is True else "fail" if result is False else "not_assessed",
                       "severity": severity, "evidence": evidence,
                       "message": f"{code.replace('_', ' ').capitalize()}: "
                                  + ("passed." if result is True else "needs attention." if result is False else "unknown."),
                       "recommendation": recommendation})

    check("language_detected", 10, bool(language) if complete and not (node and python) else None,
          manifests, "Import a single Python or Node.js application.", "blocker")
    check("framework_detected", 5, supported if parsed else None, manifests,
          "Declare a supported server framework.", "blocker")
    check("dependency_manifest_present", 15, bool(selected) if language else None, manifests,
          "Add the application's dependency manifest.", "blocker")
    check("dependency_manifest_parseable", 10, parsed, manifests, "Fix the dependency manifest.", "blocker")
    check("start_command_determined", 15, bool(start) if supported else None, manifests,
          "Declare npm start or a conventional Python app entry point.", "blocker")
    check("port_determined", 10, False if port_conflict else True if port else None,
          [port_source] if port_source else [], "Identify a single unprivileged port.", "blocker")
    check("env_contract", 10, env <= declared if complete else None, templates,
          "Document environment variable names in an example file.")
    check("container_policy", 15, True if "Dockerfile" not in present and complete else None,
          ["Dockerfile"] if "Dockerfile" in present else [], "Use StackPilot's proposed container policy.")
    check("secret_hygiene", 10, False if secret_risk else None, [],
          "Exclude local credentials before building a context.", "high")
    blockers = [item["code"] for item in checks if item["severity"] == "blocker" and item["status"] != "pass"]
    if not complete:
        blockers.append("SCAN_INCOMPLETE")
    health = bool(re.search(r"(?im)^HEALTHCHECK\s+(?!NONE\b)\S", dockerfile))
    score, coverage = score_checks(checks)
    return {
        "status": "complete" if complete else "budget_exhausted", "language": language,
        "framework": framework, "manifests": manifests, "selected_manifest": selected,
        "lockfiles": sorted(present & LOCKS), "dependency_count": len(dependencies),
        "framework_dependencies": [key for key in (*candidates, "uvicorn") if key in dependencies],
        "runtime_requirement": runtime, "has_build_script": has_build, "has_start_script": has_start,
        "start_command": start, "port": port, "port_source": port_source if ports else
        "framework convention" if port else None, "env_names": sorted(env | declared)[:200],
        "env_templates": templates, "dockerfile_present": "Dockerfile" in present,
        "compose_files": sorted(present & COMPOSE), "readme_present": any(
            name.casefold() in {"readme", "readme.md", "readme.rst", "readme.txt"} for name in present
        ), "healthcheck_present": health, "score": score, "coverage": coverage,
        "checks": checks, "blockers": blockers,
    }, fingerprint


def make_plan(report: dict) -> dict:
    language = report["language"]
    manifest = report["selected_manifest"]
    if language == "Node.js":
        locked = bool(set(report["lockfiles"]) & {"package-lock.json", "npm-shrinkwrap.json"})
        install = ["npm", "ci"] if locked else None
    elif manifest == "requirements.txt":
        install = ["python", "-m", "pip", "install", "-r", manifest]
    else:
        install = None
    build = ["npm", "run", "build"] if report["has_build_script"] else None
    blockers = list(report["blockers"])
    if not install:
        blockers.append("DEPENDENCY_INSTALL_UNDETERMINED")
    if report["framework"] == "Next.js" and not build:
        blockers.append("BUILD_SCRIPT_REQUIRED")
    if report["framework"] == "FastAPI" and "uvicorn" not in report["framework_dependencies"]:
        blockers.append("UVICORN_NOT_DECLARED")
    if report["runtime_requirement"] is None:
        blockers.append("RUNTIME_VERSION_UNDECLARED")
    return {
        "language": language, "framework": report["framework"],
        "runtime_requirement": report["runtime_requirement"],
        "install_command": install, "build_command": build, "start_command": report["start_command"],
        "required_env_names": report["env_names"], "container_port": report["port"],
        **({"persistent_data_dir": "/stackpilot-data"} if "STACKPILOT_APP_DATA_DIR" in report["env_names"] else {}),
        "port_source": report["port_source"],
        "container_policy": {"memory_mb": 512, "cpu_limit": 1, "pids_limit": 256,
                             "privileged": False, "publish_address": "127.0.0.1"},
        "health_check": "Review the declared Docker health check." if report["healthcheck_present"]
                        else "Add and verify an HTTP health endpoint.",
        "blockers": blockers,
        "risks": ["Startup, dependency installation, and port binding are unverified."]
                 + (["Existing Docker and Compose configuration requires manual review."]
                    if report["dockerfile_present"] or report["compose_files"] else []),
        "preconditions": ["Resolve blockers and verify runtime compatibility.",
                          "Review environment names and provide values in a later deployment phase."],
    }
