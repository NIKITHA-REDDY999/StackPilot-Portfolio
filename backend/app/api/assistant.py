"""Owner-scoped troubleshooting with opt-in, read-only cloud assistance."""

from datetime import timezone
import json
import math
import re
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException
from pydantic import Field, StrictBool, StringConstraints
from sqlalchemy import select

from app.api.deployments import deployment_logs, owned_deployment
from app.api.projects import CSRF, DB, Owner, StrictBody, checked_project_path, fail, owned_project, write_lock
from app.db.deployments import Deployment
from app.db.projects import Analysis, Plan
from app.services import cloud_ai
from app.services.assistant_facts import PROJECT, Topic, intent_for, normalized, project_answer, topics_for
from app.services.project_intelligence import analyze
from app.services.diagnostics import diagnose, docker_readings_notice, public_access_finding, recent_diagnostic_samples

router = APIRouter(prefix="/assistant", tags=["assistant"])
SAFE_STATUS = {"queued", "building", "starting", "running", "stopping", "stopped", "failed", "exited", "removed", "removing", "cancelled", "cancelling"}
SAFE_HEALTH = {"healthy", "unhealthy", "degraded", "starting", "stopped", "unknown"}
SAFE_NUMBERS = ("cpu_percent", "memory_percent", "response_ms", "exit_code", "restart_count")


class KeySettings(StrictBody):
    api_key: str = Field(pattern=r"^gsk_[A-Za-z0-9_-]{20,160}$")
    free_account: Literal[True]


class Question(StrictBody):
    deployment_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    allow_cloud: StrictBool = False
    allow_project_facts: StrictBool = False
    previous_topic: Topic | None = None


@router.get("/provider")
def provider(user: Owner):
    return {"configured": cloud_ai.key_path(user.id).is_file(), "provider": "Groq", "model": cloud_ai.MODEL}


@router.post("/provider", dependencies=CSRF)
def configure_provider(body: KeySettings, user: Owner):
    try:
        cloud_ai.save_key(user.id, body.api_key)
    except (OSError, ValueError):
        fail(503, "AI_SETTINGS_UNAVAILABLE", "StackPilot could not save the key on this computer.")
    return provider(user)


@router.post("/provider/test", dependencies=CSRF)
def test_provider(user: Owner):
    try:
        cloud_ai.ask_groq(user.id, "This is a connection test. Respond with a short confirmation.")
    except cloud_ai.CloudError as exc:
        return {"connected": False, "reason": exc.code}
    return {"connected": True, "reason": None}


@router.get("/deployments")
def project_deployments(project_id: str, db: DB, user: Owner):
    project = owned_project(db, user, project_id)
    rows = db.scalars(select(Deployment).where(Deployment.project_id == project.id)
                      .order_by(Deployment.created_at.desc()).limit(50))
    return [{"id": row.id, "status": row.status, "created_at": row.created_at.replace(tzinfo=timezone.utc)} for row in rows]


def project_facts(db, user, project, row, topics, intent, share):
    plan = db.get(Plan, row.plan_id)
    if not plan or plan.project_id != project.id:
        return "The selected deployment’s plan is unavailable.", None
    analysis = db.get(Analysis, plan.analysis_id)
    report, hints = {}, set()
    if analysis and analysis.project_id == project.id:
        report = analysis.report
        if (project.archived_at is None and analysis.fingerprint and
                set(topics) & {"storage", "database", "dependencies", "architecture"}):
            # Older reports only retained framework dependencies. Use the bounded
            # analyzer locally, only while authorized and only for matching files.
            try:
                with write_lock:
                    current, fingerprint = analyze(checked_project_path(db, user, project), hints=hints)
                if current["status"] != "complete" or fingerprint != analysis.fingerprint:
                    hints.clear()
            except (HTTPException, OSError):
                hints.clear()
    args = (topics, row, plan.plan_json, report, hints)
    restart = intent == "explain what changes on restart"
    return (project_answer(*args, restart=restart),
            project_answer(*args, cloud=True, restart=restart) if share else None)


def respond(body, owner_id, result, context, *, blocked=None):
    if not body.allow_cloud:
        return result
    if blocked:
        result["cloud_status"] = blocked
        return result
    storage = bool(set(context.get("subjects", ())) & {"storage", "database", "persistence", "verify_storage"})
    if storage:
        context["task"] = ("The local app already displays the evidence verbatim. Return ONLY one short "
                           "verification question ending in ? about the user's specific storage intent. "
                           "Ask whether a condition holds, without assuming it does. No explanation, paths, "
                           "commands or requests for private information.")
    try:
        answer = cloud_ai.ask_groq(owner_id, json.dumps(context, ensure_ascii=False))
    except cloud_ai.CloudError as exc:
        result["cloud_status"] = exc.code
    else:
        if storage:
            # Normalize typographic dashes only in the known mount path. Reject guessed paths.
            check = re.sub(r"/stackpilot[‐‑–]data", "/stackpilot-data", answer.strip())
            plain = check.replace("/stackpilot-data", "volume") if "/stackpilot-data" in context["evidence"] else check
            if (not re.fullmatch(r"(?i)(?:does|do|is|are|can|will|have|has|did|would|when|if|where) [\w\s,'’()-]{8,220}\?", plain)
                    or not re.search(r"data|storage|disk|mount|volume|file|persist|memory|record|restart|redeploy", plain, re.I)
                    or re.search(r"share|paste|upload|password|credentials|secret|send me|provide|guarantee", plain, re.I)):
                result["cloud_status"] = "unsafe_answer"
                return result
            result.update(mode="hybrid", groq_check=check, cloud_status="connected")
        else:
            result.update(mode="cloud", answer=answer, cloud_status="connected")
    return result


def observations(status, sample):
    # Select only fixed labels and finite numbers. Do not forward arbitrary strings from the database.
    facts = {"status": status if status in SAFE_STATUS else "unknown"}
    if status not in {"running", "exited"}:
        return facts
    if sample.get("health") in SAFE_HEALTH:
        facts["health"] = sample["health"]
    for field in SAFE_NUMBERS:
        value = sample.get(field)
        if type(value) in (int, float) and math.isfinite(value) and abs(value) < 1_000_000_000:
            facts[field] = round(value, 1)
    return facts


@router.post("/ask", dependencies=CSRF)
def ask(body: Question, db: DB, user: Owner):
    row, project = owned_deployment(db, user, body.deployment_id)
    topics = topics_for(body.question, body.previous_topic)
    topic = topics[0]
    intent = intent_for(normalized(body.question))
    context = {"topic": topic, "intent": intent}
    result = {"topic": topic, "mode": "offline", "diagnoses": [], "cloud_status": "not_requested",
              "telemetry_notice": None}
    if topic == "clarify":
        result["answer"] = "Could you specify what you want to check about this application? Try its architecture, storage, health or deployment errors."
        return respond(body, user.id, result, context, blocked="unclear_question")
    if topic == "greeting":
        result["answer"] = "Hello! I’m ready to help. What would you like to know about this application?"
        return respond(body, user.id, result, {"topic": "greeting"})
    if topic in PROJECT:
        answer, safe = project_facts(db, user, project, row, topics, intent,
                                     body.allow_cloud and body.allow_project_facts)
        result["answer"] = answer
        if not safe:
            reason = "project_consent_required" if not body.allow_project_facts else "insufficient_evidence"
            return respond(body, user.id, result, context, blocked=reason)
        context.update(subjects=topics, evidence=safe)
        return respond(body, user.id, result, context)
    if topic == "lifecycle":
        status = row.status if row.status in SAFE_STATUS else "unknown"
        result["answer"] = (f"The recorded container status is {status}. Restart reuses the same container. "
                            "Redeploy builds a replacement. Check its health before relying on it.")
        context["observations"] = {"status": status}
        return respond(body, user.id, result, context)
    samples, config = recent_diagnostic_samples(db, row)
    runtime = row.runtime_log
    if row.container_id and row.status in {"running", "exited", "failed"} and topic in {"errors", "overview"}:
        runtime = deployment_logs(row.id, db, user)["runtime"]
    issues = diagnose(row, samples, config, runtime_log=runtime)
    telemetry_notice = docker_readings_notice(row, samples)
    facts = observations(row.status, samples[0] if samples else {})
    public_status, tunnel_issue = (public_access_finding(row, project.archived_at is None)
                                   if topic in {"public", "overview"} else (None, None))
    if topic != "overview":
        fields = {"resources": SAFE_NUMBERS[:3], "memory": ("memory_percent",), "cpu": ("cpu_percent",),
                  "health": ("health", "response_ms"),
                  "errors": ("exit_code", "restart_count"), "public": ()}
        facts = {k: v for k, v in facts.items() if k == "status" or k in fields[topic]}
    if public_status and topic in {"public", "overview"}:
        facts["public_https"] = public_status
    if topic in {"memory", "cpu", "resources", "health"}:
        relevant = {"memory": {"memory", "oom"}, "cpu": {"cpu"}, "resources": {"memory", "cpu", "oom", "slow"},
                    "health": {"health", "slow", "startup", "exit", "docker"}}
        issues = [issue for issue in issues if issue.category in relevant[topic]]
    if topic == "public":
        issues = []
        telemetry_notice = None
    if tunnel_issue and topic in {"public", "overview"}:
        issues.append(tunnel_issue)
    answer = f"StackPilot recorded this deployment as {facts['status']}."
    if topic == "public":
        answer += f" The public HTTPS check is {public_status or 'inactive'}."
        answer += (" Cloudflare forwards a temporary HTTPS address to the selected app. "
                   "A restarted tunnel can get a different address. Check the current URL in Deployments.")
        context["mechanism"] = "Temporary Cloudflare Quick Tunnel to this app. Address can change after restart."
    if "health" in facts:
        answer += f" The most recent health reading is {facts['health']}."
    if topic in {"resources", "memory", "cpu"}:
        for field, label, unit in (("cpu_percent", "CPU use", "%"), ("memory_percent", "memory use", "%"),
                                   ("response_ms", "response time", " ms")):
            if field in facts:
                answer += f" Latest {label}: {facts[field]}{unit}."
        if not any(field in facts for field in ("cpu_percent", "memory_percent", "response_ms")):
            answer += " No recent resource measurements are available."
    if topic == "resources" and intent == "suggest practical improvements":
        answer += " Compare latency, CPU and memory under the same load. Profile the slow request before changing limits."
    if topic == "health" and "health" not in facts:
        answer += " No recent health result is available. Check Monitoring for a fresh probe."
    if issues:
        answer += " Review the findings and suggested fixes below."
    elif topic in {"errors", "overview"}:
        answer += " The available evidence did not match a known problem."
    result.update(answer=answer, diagnoses=issues, telemetry_notice=telemetry_notice)
    if (topic != "public" and (len(facts) == 1 or telemetry_notice)
            and not any(issue.confidence != "unknown" for issue in issues)
            and not (topic == "resources" and intent == "suggest practical improvements")):
        return respond(body, user.id, result, context, blocked="insufficient_evidence")
    # Diagnosis markers are fixed rule matches, never source log lines.
    context.update(observations=facts, findings=[
        {"category": issue.category, "confidence": issue.confidence, "marker": issue.marker}
        for issue in issues[:5]
    ])
    return respond(body, user.id, result, context)
