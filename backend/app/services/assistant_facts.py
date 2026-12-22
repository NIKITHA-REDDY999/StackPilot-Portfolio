"""Answer project questions using the version selected in the dashboard."""

import re
from difflib import get_close_matches
from typing import Literal

from app.services.dockerfile_preview import dockerfile_proposal
from app.services.project_intelligence import VERSION

Topic = Literal["storage", "database", "persistence", "verify_storage", "framework", "dependencies", "runtime",
                "ports", "configuration", "public", "resources", "cpu", "memory", "health", "errors", "overview", "clarify",
                "architecture", "security", "greeting", "lifecycle", "improve"]
PROJECT = {
    "architecture": r"architecture|front[ -]?end|back[ -]?end|full[ -]?stack|(?:explain|describe|about|what is|what does|how does) (?:my |the |this )?(?:application|app|project|system)",
    "security": r"secur(?:e|ity)|safe|vulnerabilit(?:y|ies)|privileged|authentication|permissions?",
    "improve": r"improvements?|recommendations?|improve|optimise|optimize|better",
    "verify_storage": r"(?:check|verify|confirm) (?:my |the )?(?:data storage|storage location)",
    "persistence": r"persist\w*|survive\w*|permanent\w*|lose (?:my |the )?data|data (?:disappear|remain|stay|lost)|keep (?:my |the )?data|data loss",
    "storage": r"stor(?:e[ds]?|ing|age)|sav(?:e[ds]?|ing)|where .*data\w*|data (?:location|folder|directory)|volumes?|mounts?",
    "database": r"databases?|db|sqlite3?|postgres(?:ql)?|mysql|mongodb",
    "framework": r"frameworks?|tech stack|built (?:using|with|in)|written in|technolog(?:y|ies)|fastapi|flask|express|next\.?js",
    "dependencies": r"dependenc(?:y|ies)|packages?|librar(?:y|ies)|modules?|requirements\.txt|installed",
    "runtime": r"run[ -]?time|languages?|python|node(?:\.js)?|versions?|run(?:s|ning)? on",
    "ports": r"ports?|listens?|listening|localhost",
    "configuration": r"config(?:uration|ured)?|settings|deployment plan|dockerfile|start(?:up)? command|build command|limits?",
}
DIAGNOSTICS = {
    "public": r"tunnels?|public|https|cloudflare",
    "resources": r"memory|cpu|slow|performance|resources?|ram",
    "health": r"health|healthy|unhealthy",
    "lifecycle": r"lifecycle|containers?|restarts?|redeploy\w*|shutdown|stop(?:ping|ped)?|running",
    "errors": r"logs?|crash\w*|fail\w*|errors?|stop\w*|restart\w*",
    "overview": r"overview|summary|status|summari[sz]e|how is (?:it|my app)",
}


VOCABULARY = ("database", "storage", "stored", "framework", "dependencies", "packages", "deployment",
              "performance", "healthy", "health", "security", "language", "architecture", "application",
              "container", "memory", "redeploy", "restart", "installed", "failed", "explain", "hello")


def normalized(question):
    def correct(match):
        word = match[0]
        if word in VOCABULARY or word.startswith(("redeploy", "restart", "stor", "deploy", "install")):
            return word
        return next(iter(get_close_matches(word, VOCABULARY, n=1, cutoff=.82)), word)
    return re.sub(r"\b[a-z]{4,18}\b", correct, question.lower().replace("’", "'"))


def intent_for(text):
    # Only return fixed phrases. Question text never leaves this process.
    for pattern, intent in (
        (r"redeploy\w*|replac\w*", "explain what changes on redeployment"),
        (r"restart\w*|reboot\w*", "explain what changes on restart"),
        (r"improv\w*|optimi\w*|speed up|faster|reduce", "suggest practical improvements"),
        (r"fix|resolv\w*|repair|solve|what (?:can|should) i do", "suggest the safest fix and verification"),
        (r"check|verify|confirm|find out", "show how to verify locally"),
        (r"where|location|path", "explain where data lives"),
        (r"front[ -]?end", "identify frontend technology and distinguish the backend"),
        (r"back[ -]?end", "identify backend technology and distinguish the frontend"),
        (r"how (?:does|do|can)|explain", "explain how it works"),
        (r"why|cause", "explain likely causes"),
        (r"tell me more|more detail|elaborate|what else", "expand with a concrete example"),
    ):
        if re.search(rf"\b(?:{pattern})\b", text):
            return intent
    return "answer directly"


def topics_for(question, previous):
    text = normalized(question)

    def matches(pattern):
        return re.search(rf"\b(?:{pattern})\b", text)

    about_data = previous in {"storage", "database", "persistence", "verify_storage"}
    data = matches(r"data|records?|database|files?|volume|storage|sqlite|saved|persist\w*")
    if matches(r"fail\w*|crash\w*|errors?|runtime logs?|went wrong|won.t start|not working|doesn.t work"):
        return ["public" if matches(DIAGNOSTICS["public"]) else "errors"]
    if matches(r"health\w*|unhealthy|alive|responding"):
        return ["health"]
    if matches(r"performance|slow\w*|latency|faster|speed up|response time"):
        return ["resources"]
    if matches(r"cpu|memory|ram") and not matches(r"limits?|configuration"):
        if matches("cpu") and matches("memory|ram"):
            return ["resources"]
        return ["cpu" if matches("cpu") else "memory"]
    if matches(PROJECT["security"]):
        return ["security"]
    if matches(DIAGNOSTICS["public"]):
        return ["public"]
    if (data or about_data) and matches(r"restart\w*|redeploy\w*|replac\w*|remov\w*|disappear|survive|remain|lost|reboot\w*") and not matches(r"cpu|memory"):
        return ["persistence"]
    if about_data and matches(r"how (?:do|can) i (?:check|verify|confirm|find out) (?:that|it)|tell me more"):
        return ["verify_storage"]
    if about_data and matches(r"where (?:is|does) (?:it|that)") and not matches(r"run|listen|port"):
        return ["storage"]
    if matches(r"what happens if i redeploy|how (?:can|do) i (?:stop|start|restart|redeploy)|container status"):
        return ["lifecycle"]
    topics = [key for key, pattern in PROJECT.items() if matches(pattern)]
    if topics:
        specific = [key for key in topics if key not in {"architecture", "improve"}]
        return specific or topics[:1]
    if matches(r"hello|hi|hey|good morning|how are you") and not matches(r"cpu|memory|status|container"):
        return ["greeting"]
    if previous and matches(r"fix (?:it|this|that)|what (?:should|can) i do|elaborate|more detail|how about that"):
        return [previous]
    for key, pattern in DIAGNOSTICS.items():
        if matches(pattern):
            return [key]
    if previous and re.fullmatch(r"(?:tell me more|explain (?:it|that|more)|which ones?|why|how so|what else)[?.! ]*", text):
        return [previous]
    return ["clarify"]


DATABASE_HINTS = {
    "SQLite": {"better-sqlite3", "sqlite3", "aiosqlite", "SQLite import"},
    "PostgreSQL": {"pg", "postgres", "psycopg", "psycopg2", "psycopg2-binary", "asyncpg"},
    "MySQL": {"mysql", "mysql2", "pymysql"},
    "MongoDB": {"mongodb", "mongoose", "pymongo"},
}


SAFE_PACKAGES = set().union(*DATABASE_HINTS.values()) - {"SQLite import"} | {
    "sqlalchemy", "prisma", "sequelize", "pydantic", "requests", "cors", "dotenv", "bcrypt", "redis", "httpx"
}


def project_answer(topics, row, plan, report, hints, *, cloud=False, restart=False):
    # Cloud rendering excludes addresses, commands, filenames and free-form report strings.
    architecture = "architecture" in topics
    if architecture:
        topics = ["framework", "runtime", "dependencies", "database"]
    sections = []
    volume = plan.get("persistent_data_dir") == "/stackpilot-data"
    if "security" in topics:
        policy = plan.get("container_policy", {})
        if policy.get("privileged") is False:
            sections.append("The plan disables privileged container mode.")
        if policy.get("publish_address") == "127.0.0.1":
            sections.append("The planned host binding is loopback only. A separate public tunnel may still expose the app.")
        sections.append("This is not a security audit. Check public access, login requirements, dependency updates and secret handling.")
    if "improve" in topics:
        if report.get("lockfiles") == []:
            sections.append("Analysis found no dependency lockfile. Pin versions for reproducible builds.")
        if report.get("healthcheck_present") is False:
            sections.append("Consider a lightweight health check for the app.")
        sections.append("Start with unresolved readiness checks. Compare response time and memory under the same workload before and after each change.")
    if "verify_storage" in topics:
        sections.append("Check the database connection settings locally. For SQLite, find the file path used when "
                        "the app opens its database. An in-memory database disappears when the process exits. "
                        "For a remote database, check storage with its provider. Keep connection strings private.")
        if volume:
            sections.append("Check whether the path starts with /stackpilot-data/ inside the container.")
    elif "persistence" in topics and restart:
        sections.append("Restarting the same container normally retains files on disk. In-memory data disappears.")
        sections.append("The plan maps /stackpilot-data to a volume. I can’t confirm your app writes there."
                        if volume else "Replacing the container can discard local files. No volume is confirmed.")
        sections.append("Verify the database path before relying on persistence.")
    elif "persistence" in topics and volume:
        sections.append("The plan maps /stackpilot-data to a volume. When both versions use "
                        "persistent storage, StackPilot pauses the old app and tests its replacement on a copy. "
                        "It keeps the original if the replacement fails. I can’t confirm your records use that folder.")
    elif "storage" in topics or "persistence" in topics:
        if volume:
            sections.append("The plan maps /stackpilot-data inside the app to a Docker volume on this computer. "
                            "That’s a folder Docker keeps separately from the app. I can’t verify which files the app writes there.")
        elif plan:
            sections.append("This plan has no StackPilot data volume. Files kept only inside a container can be "
                            "lost when it is replaced. The app may use external storage.")
        else:
            sections.append("The storage configuration is unavailable.")
    if "storage" in topics or "database" in topics:
        matches = [f"{name} ({', '.join(sorted(keys & hints))})" for name, keys in DATABASE_HINTS.items() if keys & hints]
        if matches:
            sections.append("Database clues in the matching project files: " + ", ".join(matches) +
                            ". These do not confirm a live connection or the location of your records.")
        else:
            sections.append("I can’t verify the database or its location. Check the app’s database connection settings locally.")
    if "framework" in topics or "configuration" in topics:
        framework = plan.get("framework") or report.get("framework")
        sections.append(f"Detected framework: {framework}." if framework in {"Express", "Next.js", "FastAPI", "Flask", "Django", "React"}
                        else "No framework was confirmed.")
    if "dependencies" in topics:
        count = report.get("dependency_count")
        names = set(report.get("framework_dependencies", [])) & {
            "express", "fastapi", "flask", "django", "react", "next", "uvicorn"}
        names.update(hints & SAFE_PACKAGES)
        if architecture:
            if framework in {"FastAPI", "Flask", "Django", "Express"}:
                sections.append("This is a backend framework. A separate frontend is not confirmed.")
            elif framework in {"React", "Next.js"}:
                sections.append("This supports a frontend. A separate backend is not confirmed.")
            else:
                sections.append("The frontend and backend roles are not established.")
        sections.append(f"The analysis counted {count} declared dependencies." if type(count) is int
                        else "The dependency count is unavailable.")
        if names:
            sections.append("Recognized packages: " + ", ".join(sorted(names)) + ".")
        sections.append("Declarations do not prove what is installed. Verify against the built image or installation log.")
    proposal = dockerfile_proposal(plan) if not cloud and set(topics) & {"configuration", "runtime"} else None
    if "runtime" in topics or "configuration" in topics:
        language = plan.get("language") or report.get("language")
        requirement = plan.get("runtime_requirement") or report.get("runtime_requirement")
        if language in {"Python", "Node.js"}:
            version = requirement if isinstance(requirement, str) and VERSION.fullmatch(requirement) and (not cloud or re.fullmatch(r"[~^<>=v]*[0-9]{1,3}(?:[.][0-9x]{1,3}){0,2}", requirement)) else "unspecified"
            sections.append(f"Runtime: {language}. Required version: {version}.")
            if proposal:
                sections.append(f"Planned Docker image: {proposal.splitlines()[0][5:]}.")
        else:
            sections.append("The runtime is unknown.")
    if "ports" in topics or "configuration" in topics:
        sections.append(f"App port inside Docker: {row.app_port}.")
        if not cloud:
            sections.append(f"Recorded local address: 127.0.0.1:{row.host_port}." if row.host_port
                        else "No local port mapping was recorded.")
    if "configuration" in topics:
        if proposal:
            for key, label in (("install_command", "Install"), ("build_command", "Build"), ("start_command", "Start")):
                if plan.get(key):
                    sections.append(f"{label}: " + " ".join(plan[key]))
        elif not cloud:
            sections.append("I can’t verify the Docker commands.")
        policy = plan.get("container_policy", {})
        if all(type(policy.get(k)) in (int, float) for k in ("memory_mb", "cpu_limit")):
            sections.append(f"Planned limits: {policy['memory_mb']} MB memory and {policy['cpu_limit']} CPU.")
    return "\n\n".join(sections)
