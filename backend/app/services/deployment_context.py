"""Bounded source snapshots. Only reviewed bytes go to the Docker Engine."""

from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import re
import stat
import tarfile

from app.services.dockerfile_preview import IGNORE, dockerfile_proposal
from app.services.project_files import UnsafePath, checked_path, is_link, read_project_file

MAX_TOTAL = 8 * 1024 * 1024
MAX_FILE = 2 * 1024 * 1024
MAX_ENTRIES = 2000
MAX_DEPTH = 12
SKIP_DIRS = {
    ".git", ".hg", ".svn", ".ssh", ".aws", ".gnupg", ".docker", ".vscode", ".idea",
    "node_modules", ".venv", "venv", "__pycache__", ".next", ".cache", ".turbo",
    "dist", "build", "coverage", ".pytest_cache", ".mypy_cache",
}
ROOT_FILES = {
    "requirements.txt", "pyproject.toml", "package.json", "package-lock.json",
    "npm-shrinkwrap.json", "tsconfig.json", "jsconfig.json",
}
CODE_SUFFIXES = {
    ".py", ".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".tsx", ".jsx",
    ".html", ".jinja", ".jinja2", ".css", ".scss", ".svg",
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".woff", ".woff2",
}
PRIVATE_TEXT = re.compile(
    rb"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|"
    rb"(?:https?|git\+https?)://[^/\s:@]+:[^/\s@]+@"
)
PUBLIC_TEXT = {".json", ".txt", ".md"}


class ContextError(ValueError):
    pass


def collect(root: Path) -> dict[str, bytes]:
    entries: dict[str, bytes] = {}
    directories = [(root, 0)]
    count = 0
    total = 0
    try:
        while directories:
            directory, depth = directories.pop()
            checked_path(directory)
            with os.scandir(directory) as files:
                for entry in files:
                    count += 1
                    if count > MAX_ENTRIES:
                        raise ContextError("PROJECT_CONTEXT_TOO_LARGE")
                    name = entry.name.lower()
                    if name.startswith(".") or name in SKIP_DIRS:
                        continue
                    info = entry.stat(follow_symlinks=False)
                    if is_link(info):
                        raise ContextError("UNSAFE_PROJECT_PATH")
                    path = Path(entry.path)
                    if stat.S_ISDIR(info.st_mode):
                        if depth >= MAX_DEPTH:
                            raise ContextError("PROJECT_CONTEXT_TOO_LARGE")
                        directories.append((path, depth + 1))
                        continue
                    relative = path.relative_to(root)
                    if not ((depth == 0 and name in ROOT_FILES) or path.suffix.lower() in CODE_SUFFIXES
                            or (relative.parts[0].lower() in {"public", "static"}
                                and path.suffix.lower() in PUBLIC_TEXT)):
                        continue
                    data = read_project_file(path, root, MAX_FILE)
                    total += len(data)
                    if len(data) > MAX_FILE or total > MAX_TOTAL:
                        raise ContextError("PROJECT_CONTEXT_TOO_LARGE")
                    if PRIVATE_TEXT.search(data):
                        raise ContextError("SENSITIVE_PROJECT_CONTENT")
                    entries[relative.as_posix()] = data
    except (OSError, UnsafePath) as exc:
        raise ContextError("UNSAFE_PROJECT_PATH") from exc
    return entries


def prepare(root: Path, plan: dict) -> tuple[dict[str, bytes], str]:
    dockerfile = dockerfile_proposal(plan)
    if not dockerfile:
        raise ContextError("UNSUPPORTED_DEPLOYMENT")
    entries = collect(root)
    if plan["language"] == "Python" and "requirements.txt" not in entries:
        raise ContextError("UNSUPPORTED_DEPLOYMENT")
    if plan["language"] == "Node.js" and (
        "package.json" not in entries or not {"package-lock.json", "npm-shrinkwrap.json"} & entries.keys()
    ):
        raise ContextError("UNSUPPORTED_DEPLOYMENT")
    # Verify effective cgroups before any project or dependency code can run.
    probe = (
        'RUN test "$(cat /sys/fs/cgroup/memory.max)" = 1073741824'
        ' && test "$(cat /sys/fs/cgroup/memory.swap.max)" = 0'
        ' && test "$(cat /sys/fs/cgroup/cpu.max)" = "100000 100000"'
        ' && echo STACKPILOT_LIMITS_VERIFIED'
    )
    base, body = dockerfile.split("\n", 1)
    entries.update({"Dockerfile": f"{base}\n{probe}\n{body}".encode(), ".dockerignore": IGNORE.encode()})
    digest = sha256()
    for name, data in sorted(entries.items()):
        digest.update(name.encode() + b"\0" + sha256(data).digest())
    return entries, digest.hexdigest()


def tar_context(entries: dict[str, bytes], deployment_id: str) -> bytes:
    assert re.fullmatch(r"[a-f0-9]{32}", deployment_id)
    base, body = entries["Dockerfile"].split(b"\n", 1)
    dockerfile = (
        base + f"\nLABEL io.stackpilot.build={deployment_id}\n".encode() + body
        + f'\nLABEL io.stackpilot.build="" io.stackpilot.deployment={deployment_id}\n'.encode()
    )
    output = BytesIO()
    with tarfile.open(fileobj=output, mode="w") as tar:
        for name, data in sorted({**entries, "Dockerfile": dockerfile}.items()):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o644
            tar.addfile(info, BytesIO(data))
    return output.getvalue()
