"""Owner-scoped observability APIs for the local workspace."""

import re
import shutil
import time
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Query, Response
from pydantic import BaseModel
from sqlalchemy import Integer, cast, func, select, update

from app.api.deployments import deployment_logs, owned_deployment, rows_for
from app.api.projects import CSRF, DB, Owner, fail
from app.config import settings
from app.db.deployments import Deployment
from app.db.monitoring import Incident, IncidentEvent, MetricSample, MonitoringConfig
from app.db.projects import Project
from app.services.diagnostics import diagnose, docker_readings_notice, public_access_finding, recent_diagnostic_samples
from app.services.docker_status import docker_status
from app.services.host_metrics import windows_metrics
from app.services.monitoring import METRICS, MonitorSettings, runtime_sample_cutoff

router = APIRouter(tags=["observability"])
RANGES = {"5m": 300, "15m": 900, "1h": 3600, "24h": 86400, "7d": 604800}
Range = Literal["5m", "15m", "1h", "24h", "7d"]
LEVELS = {
    "error": re.compile(r"(?:^|[\s\[])(?:ERROR|FATAL|CRITICAL)(?:[:\]\s]|$)|\bnpm error\b"),
    "warning": re.compile(r"(?:^|[\s\[])(?:WARN|WARNING)(?:[:\]\s]|$)|\bnpm warn\b"),
}


def latest(db, deployment):
    samples = select(MetricSample).where(MetricSample.deployment_id == deployment.id)
    if deployment.status == "running":
        samples = samples.where(MetricSample.sampled_at > runtime_sample_cutoff(deployment))
    return db.scalar(samples.order_by(MetricSample.sampled_at.desc(), MetricSample.id.desc()).limit(1))


@router.get("/deployments/{deployment_id}/diagnosis")
def deployment_diagnosis(deployment_id: str, db: DB, user: Owner):
    deployment, project = owned_deployment(db, user, deployment_id)
    samples, config = recent_diagnostic_samples(db, deployment)
    issues = diagnose(deployment, samples, config)
    _, tunnel_issue = public_access_finding(deployment, project.archived_at is None)
    if tunnel_issue:
        issues.append(tunnel_issue)
    return {"mode": "offline", "diagnoses": issues,
            "telemetry_notice": docker_readings_notice(deployment, samples)}


def display_sample(deployment, sample):
    previous = sample.data if sample else None
    if deployment.status in {"stopped", "removed", "removing"}:
        return {**(previous or {}), "state": deployment.status, "health": "stopped"}
    if deployment.status == "stopping":
        return {**(previous or {}), "state": "stopping", "health": "unknown"}
    if deployment.status in {"queued", "building", "starting"}:
        return {**(previous or {}), "state": deployment.status, "health": "starting"}
    return previous


def incidents_for(user):
    return select(Incident, Project.name).join(Deployment, Deployment.id == Incident.deployment_id).join(
        Project, Project.id == Deployment.project_id).where(Project.owner_id == user.id)


def describe(row, project_name):
    return {"id": row.id, "project": project_name, "deployment_id": row.deployment_id, "category": row.category,
            "state": row.state, "severity": row.severity, "detected_at": row.detected_at,
            "last_seen_at": row.last_seen_at, "resolved_at": row.resolved_at, **row.diagnosis}


@router.get("/monitoring")
def monitoring(db: DB, user: Owner):
    items = []
    for row, project in db.execute(rows_for(db, user).where(Deployment.status != "removed")
                                                   .order_by(Deployment.updated_at.desc()).limit(200)):
        sample = latest(db, row)
        items.append({"id": row.id, "project_id": project.id, "project": project.name, "status": row.status,
                      "sampled_at": sample.sampled_at if sample else None, "sample": display_sample(row, sample)})
    disk = shutil.disk_usage(settings.data_dir)
    return {"deployments": items, "host": {**windows_metrics(), "disk_free_bytes": disk.free},
            "docker": docker_status(), "backend": "ok", "database": "ok"}


@router.get("/deployments/{deployment_id}/monitoring")
def history(deployment_id: str, db: DB, user: Owner, window: Range = "15m"):
    deployment, _ = owned_deployment(db, user, deployment_id)
    seconds = RANGES[window]
    cutoff = int(time.time()) - seconds
    bucket_width = max(10, seconds // 120)
    bucket = (cast(MetricSample.sampled_at / bucket_width, Integer) * bucket_width).label("sampled_at")
    sample = latest(db, deployment)
    config = db.get(MonitoringConfig, deployment_id)
    fields = [func.avg(func.json_extract(MetricSample.data, f"$.{name}")).label(name) for name in METRICS]
    where = (MetricSample.deployment_id == deployment_id, MetricSample.sampled_at >= cutoff)
    points = db.execute(select(bucket, *fields).where(*where).group_by(bucket).order_by(bucket)).mappings()
    statistics = {}
    columns = []
    for name in METRICS:
        field = func.json_extract(MetricSample.data, f"$.{name}")
        columns.extend((func.min(field), func.max(field), func.avg(field)))
    totals = db.execute(select(*columns).where(*where)).one()
    for index, name in enumerate(METRICS):
        statistics[name] = dict(zip(("min", "max", "average"), totals[index * 3:index * 3 + 3]))
    return {"points": [dict(row) for row in points], "statistics": statistics,
            "sample": display_sample(deployment, sample), "sampled_at": sample.sampled_at if sample else None,
            "settings": config.values if config else MonitorSettings().model_dump()}


@router.post("/deployments/{deployment_id}/monitoring/config", dependencies=CSRF)
def configure(deployment_id: str, body: MonitorSettings, db: DB, user: Owner):
    owned_deployment(db, user, deployment_id)
    db.merge(MonitoringConfig(deployment_id=deployment_id, values=body.model_dump()))
    db.commit()
    return body


@router.get("/incidents")
def incidents(db: DB, user: Owner, state: str | None = None, category: str | None = None,
              severity: str | None = None, project_id: str | None = None, deployment_id: str | None = None):
    query = incidents_for(user)
    for value, field in ((state, Incident.state), (category, Incident.category), (severity, Incident.severity),
                         (project_id, Project.id), (deployment_id, Deployment.id)):
        if value:
            query = query.where(field == value)
    return [describe(row, name) for row, name in db.execute(query.order_by(Incident.detected_at.desc()).limit(200))]


def require_incident(db, user, incident_id):
    pair = db.execute(incidents_for(user).where(Incident.id == incident_id)).first()
    if not pair:
        fail(404, "INCIDENT_NOT_FOUND", "Incident not found.")
    return pair


@router.get("/incidents/{incident_id}")
def incident(incident_id: int, db: DB, user: Owner):
    row, name = require_incident(db, user, incident_id)
    events = db.scalars(select(IncidentEvent).where(IncidentEvent.incident_id == incident_id)
                       .order_by(IncidentEvent.id.desc()).limit(100))
    return {**describe(row, name), "timeline": [{"at": event.occurred_at, "action": event.action} for event in events]}


class IncidentAction(BaseModel):
    state: Literal["acknowledged", "investigating", "resolved"]


@router.post("/incidents/{incident_id}", dependencies=CSRF)
def change_incident(incident_id: int, body: IncidentAction, db: DB, user: Owner):
    row, name = require_incident(db, user, incident_id)
    if row.state != body.state:
        if row.resolved_at is not None:
            fail(409, "INCIDENT_RESOLVED", "This incident is already resolved.")
        now = int(time.time())
        row.state = body.state
        row.resolved_at = now if body.state == "resolved" else None
        if row.resolved_at:
            row.diagnosis = {**row.diagnosis, "awaiting_recovery": True}
        db.add(IncidentEvent(incident_id=row.id, occurred_at=now, action=body.state))
        db.commit()
    return describe(row, name)


def notifications_for(user):
    return select(IncidentEvent, Incident, Project.name).join(Incident, Incident.id == IncidentEvent.incident_id).join(
        Deployment, Deployment.id == Incident.deployment_id).join(Project, Project.id == Deployment.project_id).where(
        IncidentEvent.notify.is_(True), Project.owner_id == user.id)


@router.get("/notifications")
def notifications(db: DB, user: Owner):
    query = notifications_for(user)
    unread = db.scalar(select(func.count()).select_from(query.where(IncidentEvent.read_at.is_(None)).subquery()))
    entries = db.execute(query.order_by(IncidentEvent.id.desc()).limit(100))
    return {"unread": unread, "items": [{"id": event.id, "incident_id": row.id, "project": name,
             "title": row.diagnosis["title"], "severity": row.severity, "action": event.action,
             "occurred_at": event.occurred_at, "read_at": event.read_at} for event, row, name in entries]}


@router.post("/notifications/read", dependencies=CSRF)
def read_notifications(db: DB, user: Owner, notification_id: int | None = None):
    ids = notifications_for(user).with_only_columns(IncidentEvent.id)
    if notification_id is not None:
        ids = ids.where(IncidentEvent.id == notification_id)
    db.execute(update(IncidentEvent).where(IncidentEvent.id.in_(ids), IncidentEvent.read_at.is_(None))
               .values(read_at=int(time.time())))
    db.commit()
    return Response(status_code=204)


@router.get("/deployments/{deployment_id}/log-entries")
def filtered_logs(deployment_id: str, db: DB, user: Owner, source: Literal["build", "runtime"] = "runtime",
                  search: str = Query("", max_length=100), level: Literal["all", "error", "warning"] = "all",
                  since: int | None = None, until: int | None = None, export: bool = False):
    raw = deployment_logs(deployment_id, db, user)[source]
    rows = []
    for line in (raw or "").splitlines():
        if search.casefold() not in line.casefold() or (level != "all" and not LEVELS[level].search(line)):
            continue
        try:
            stamp = int(datetime.fromisoformat(line.split(maxsplit=1)[0]).timestamp())
        except (ValueError, IndexError, OverflowError, OSError):
            stamp = None
        if since is not None and (stamp is None or stamp < since) or until is not None and (stamp is None or stamp > until):
            continue
        rows.append({"timestamp": stamp, "text": line})
    if export:
        return Response("\n".join(row["text"] for row in rows), media_type="text/plain",
                        headers={"Content-Disposition": f'attachment; filename="stackpilot-{source}.txt"',
                                 "Cache-Control": "no-store"})
    return {"available": raw is not None, "entries": rows}
