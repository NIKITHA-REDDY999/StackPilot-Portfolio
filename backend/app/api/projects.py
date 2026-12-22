"""Authenticated Phase 2 routes. All writes share the existing CSRF dependency."""

from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.api.deps import csrf_required, get_current_user
from app.core.security import generate_session_token, hash_token
from app.db.deployments import Deployment
from app.db.models import AuditEvent, User, _now
from app.db.projects import AllowedRoot, Analysis, Approval, ImportPreview, Plan, Project
from app.db.session import get_db
from app.services.deployment_context import ContextError, prepare
from app.services.dockerfile_preview import IGNORE, dockerfile_proposal
from app.services.project_files import UnsafePath, inside, project_directory
from app.services.project_intelligence import analyze, canonical_json, make_plan

router = APIRouter(tags=["project intelligence"])
DB = Annotated[Session, Depends(get_db)]
Owner = Annotated[User, Depends(get_current_user)]
CSRF = [Depends(csrf_required)]

# The local API runs in a single process. Serialize authorization changes,
# scans and plan decisions so review cannot race with revocation or analysis.
write_lock = Lock()


class StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PathBody(StrictBody):
    path: str = Field(min_length=1, max_length=4096)


class ConfirmBody(StrictBody):
    confirmation_token: str = Field(min_length=32, max_length=64)


class DecisionBody(StrictBody):
    plan_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


def fail(status: int, code: str, message: str):
    raise HTTPException(status, detail={"code": code, "message": message})


def directory(value: str) -> Path:
    try:
        return project_directory(value)
    except UnsafePath:
        fail(422, "PATH_NOT_ALLOWED", "Choose an existing, safe, local folder.")


def audit(db: Session, user: User, action: str, target: str | None = None):
    db.add(AuditEvent(user_id=user.id, action=action, target_id=target, result="ok"))


def roots(db: Session, user: User):
    return db.scalars(select(AllowedRoot).where(
        AllowedRoot.owner_id == user.id, AllowedRoot.revoked_at.is_(None)
    )).all()


def owned_project(db: Session, user: User, project_id: str, *, include_archived=False) -> Project:
    project = db.get(Project, project_id)
    if not project or project.owner_id != user.id or (project.archived_at is not None and not include_archived):
        fail(404, "NOT_FOUND", "Project not found.")
    return project


def checked_project_path(db: Session, user: User, project: Project) -> Path:
    root = db.get(AllowedRoot, project.root_id, populate_existing=True)
    if not root or root.owner_id != user.id or root.revoked_at is not None:
        fail(409, "IMPORT_ROOT_REVOKED", "The project's import authorization is no longer active.")
    path = directory(project.source_path)
    if not inside(path, directory(root.canonical_path)):
        fail(403, "PATH_NOT_ALLOWED", "The project is outside its authorized folder.")
    return path


def latest_analysis(db: Session, project: Project):
    return db.scalar(select(Analysis).where(Analysis.project_id == project.id)
                     .order_by(Analysis.created_at.desc(), Analysis.id.desc()).limit(1))


def latest_plan(db: Session, project: Project):
    return db.scalar(select(Plan).where(Plan.project_id == project.id)
                     .order_by(Plan.version.desc()).limit(1))


def project_json(project: Project):
    return {"id": project.id, "name": project.name, "source_path": project.source_path,
            "created_at": project.created_at}


def analysis_json(result: Analysis):
    return {**result.report, "id": result.id, "project_id": result.project_id,
            "created_at": result.created_at}


def plan_json(db: Session, plan: Plan):
    approval = db.scalar(select(Approval).where(Approval.plan_id == plan.id))
    return {**plan.plan_json, "id": plan.id, "analysis_id": plan.analysis_id,
            "version": plan.version, "status": plan.status, "plan_hash": plan.plan_hash,
            "created_at": plan.created_at, "rejected_at": plan.rejected_at,
            "approved": plan.status == "ready" and approval is not None,
            "approved_at": approval.created_at if approval else None}


def preview(db: Session, user: User, path: Path, root_id: str | None):
    token = generate_session_token()
    expires = _now() + timedelta(minutes=10)
    db.add(ImportPreview(owner_id=user.id, canonical_path=str(path), root_id=root_id,
                         token_hash=hash_token(token), expires_at=expires))
    audit(db, user, "project.preview" if root_id else "import_root.preview")
    db.commit()
    return {"canonical_path": str(path), "name": path.name,
            "confirmation_token": token, "expires_at": expires}


def consume(db: Session, user: User, body: ConfirmBody, project: bool):
    token = db.scalar(select(ImportPreview).where(
        ImportPreview.owner_id == user.id,
        ImportPreview.token_hash == hash_token(body.confirmation_token),
        ImportPreview.expires_at > _now(), ImportPreview.consumed_at.is_(None),
        ImportPreview.root_id.is_not(None) if project else ImportPreview.root_id.is_(None),
    ))
    if not token:
        fail(410, "CONFIRMATION_EXPIRED", "Preview the folder again before confirming.")
    token.consumed_at = _now()
    return token


@router.get("/import-roots")
def list_roots(db: DB, user: Owner):
    items = [{"id": root.id, "canonical_path": root.canonical_path, "created_at": root.created_at}
             for root in roots(db, user)]
    return {"roots": items, "import_available": bool(items)}


@router.post("/import-roots/preview", dependencies=CSRF)
def preview_root(body: PathBody, db: DB, user: Owner):
    return preview(db, user, directory(body.path), None)


@router.post("/import-roots/confirm", status_code=201, dependencies=CSRF)
def confirm_root(body: ConfirmBody, db: DB, user: Owner):
    with write_lock:
        token = consume(db, user, body, False)
        path = directory(token.canonical_path)
        if any(Path(root.canonical_path) == path for root in roots(db, user)):
            fail(409, "ROOT_EXISTS", "This folder is already authorized.")
        root = AllowedRoot(owner_id=user.id, canonical_path=str(path))
        db.add(root)
        db.flush()
        audit(db, user, "import_root.confirm", root.id)
        db.commit()
        return {"id": root.id, "canonical_path": root.canonical_path}


@router.delete("/import-roots/{root_id}", status_code=204, dependencies=CSRF)
def revoke_root(root_id: str, db: DB, user: Owner):
    from app.api.deployments import operations

    with write_lock, operations:
        root = db.get(AllowedRoot, root_id)
        if not root or root.owner_id != user.id:
            fail(404, "NOT_FOUND", "Import folder not found.")
        root.revoked_at = _now()
        projects = select(Project.id).where(Project.root_id == root.id)
        db.execute(update(Plan).where(Plan.project_id.in_(projects), Plan.status == "ready")
                   .values(status="superseded"))
        db.execute(update(Deployment).where(Deployment.project_id.in_(projects), Deployment.public_requested.is_(True))
                   .values(public_requested=False))
        audit(db, user, "import_root.revoke", root.id)
        db.commit()
        confirm_project_tunnels_revoked(db, projects)


def ensure_unique(db: Session, user: User, path: Path):
    if db.scalar(select(Project.id).where(
        Project.owner_id == user.id, Project.source_path == str(path), Project.archived_at.is_(None)
    )):
        fail(409, "PROJECT_EXISTS", "This project is already imported.")


@router.post("/projects/preview", dependencies=CSRF)
def preview_project(body: PathBody, db: DB, user: Owner):
    approved = roots(db, user)
    if not approved:
        fail(403, "IMPORT_ROOT_REQUIRED", "Authorize an import folder first.")
    candidate = Path(body.path)
    # Avoid probing or resolving paths outside the user's grants.
    candidates = sorted((r for r in approved if inside(candidate, Path(r.canonical_path))),
                        key=lambda r: len(r.canonical_path), reverse=True)
    if not candidates:
        fail(403, "PATH_NOT_ALLOWED", "Choose a directory inside an authorized folder.")
    path = directory(body.path)
    selected = next((r for r in candidates if inside(path, directory(r.canonical_path))), None)
    if selected is None:
        fail(403, "PATH_NOT_ALLOWED", "Choose a directory inside an authorized folder.")
    ensure_unique(db, user, path)
    return preview(db, user, path, selected.id)


@router.post("/projects/import", status_code=201, dependencies=CSRF)
def import_project(body: ConfirmBody, db: DB, user: Owner):
    with write_lock:
        token = consume(db, user, body, True)
        project = Project(owner_id=user.id, root_id=token.root_id, source_path=token.canonical_path,
                          name=Path(token.canonical_path).name)
        path = checked_project_path(db, user, project)
        ensure_unique(db, user, path)
        db.add(project)
        db.flush()
        audit(db, user, "project.import", project.id)
        db.commit()
        return project_json(project)


@router.get("/projects")
def list_projects(db: DB, user: Owner):
    analysis_id = (
        select(Analysis.id).where(Analysis.project_id == Project.id)
        .order_by(Analysis.created_at.desc(), Analysis.id.desc()).limit(1)
        .correlate(Project).scalar_subquery()
    )
    plan_id = (
        select(Plan.id).where(Plan.project_id == Project.id)
        .order_by(Plan.version.desc()).limit(1).correlate(Project).scalar_subquery()
    )
    rows = db.execute(
        select(Project, Analysis, Plan.status)
        .outerjoin(Analysis, Analysis.id == analysis_id)
        .outerjoin(Plan, Plan.id == plan_id)
        .where(Project.owner_id == user.id, Project.archived_at.is_(None))
        .order_by(Project.created_at.desc())
    )
    return [{**project_json(project), "latest_plan_status": plan_status,
             "latest_analysis": {
                 "language": result.report["language"], "framework": result.report["framework"],
                 "score": result.report["score"], "created_at": result.created_at,
             } if result else None}
            for project, result, plan_status in rows]


@router.get("/projects/{project_id}")
def get_project(project_id: str, db: DB, user: Owner):
    project = owned_project(db, user, project_id)
    result = latest_analysis(db, project)
    plan = latest_plan(db, project)
    return {**project_json(project), "latest_analysis": analysis_json(result) if result else None,
            "latest_plan": plan_json(db, plan) if plan else None}


def supersede(db: Session, project: Project):
    db.execute(update(Plan).where(Plan.project_id == project.id, Plan.status.in_(["ready", "blocked"]))
               .values(status="superseded"))


@router.post("/projects/{project_id}/archive", status_code=204, dependencies=CSRF)
def archive(project_id: str, db: DB, user: Owner):
    from app.api.deployments import operations

    with write_lock, operations:
        project = owned_project(db, user, project_id, include_archived=True)
        if project.archived_at is None:
            project.archived_at = _now()
            db.execute(update(Deployment).where(Deployment.project_id == project.id, Deployment.public_requested.is_(True))
                       .values(public_requested=False))
            supersede(db, project)
            audit(db, user, "project.archive", project.id)
            db.commit()
        confirm_project_tunnels_revoked(db, select(Project.id).where(Project.id == project_id))


def confirm_project_tunnels_revoked(db, projects):
    from app.services.local_docker import DockerError
    from app.services.public_tunnels import public_tunnels

    pending = False
    for row in db.scalars(select(Deployment).where(
        Deployment.project_id.in_(projects), Deployment.public_requested.is_(False)
    )):
        try:
            public_tunnels.suspend(row)
            row.public_requested = None
            public_tunnels.suspended.discard(row.id)
        except DockerError:
            pending = True
    db.commit()
    if pending:
        fail(503, "PUBLIC_REVOCATION_PENDING", "The change was saved. Docker has not confirmed public access stopped. StackPilot will retry.")


@router.post("/projects/{project_id}/analyze", dependencies=CSRF)
def run_analysis(project_id: str, db: DB, user: Owner):
    with write_lock:
        project = owned_project(db, user, project_id)
        report, fingerprint = analyze(checked_project_path(db, user, project))
        previous = latest_analysis(db, project)
        if previous and fingerprint and previous.fingerprint == fingerprint and previous.report == report:
            return analysis_json(previous)
        supersede(db, project)
        result = Analysis(project_id=project.id, report=report, fingerprint=fingerprint)
        db.add(result)
        db.flush()
        audit(db, user, "analysis.run", result.id)
        db.commit()
        return analysis_json(result)


@router.get("/projects/{project_id}/analyses/latest")
def get_latest_analysis(project_id: str, db: DB, user: Owner):
    result = latest_analysis(db, owned_project(db, user, project_id))
    if not result:
        fail(404, "NOT_FOUND", "Run analysis first.")
    return analysis_json(result)


@router.get("/analyses/{analysis_id}")
def get_analysis(analysis_id: str, db: DB, user: Owner):
    result = db.get(Analysis, analysis_id)
    if not result:
        fail(404, "NOT_FOUND", "Analysis not found.")
    owned_project(db, user, result.project_id)
    return analysis_json(result)


def ensure_fresh(db: Session, user: User, project: Project, result: Analysis):
    path = checked_project_path(db, user, project)
    current, fingerprint = analyze(path)
    if current != result.report or fingerprint != result.fingerprint:
        supersede(db, project)
        audit(db, user, "plan.invalidate", project.id)
        db.commit()
        fail(409, "STALE_ANALYSIS", "Project files changed. Run analysis and review a new plan.")


@router.post("/projects/{project_id}/plans", status_code=201, dependencies=CSRF)
def generate_plan(project_id: str, db: DB, user: Owner):
    with write_lock:
        project = owned_project(db, user, project_id)
        result = latest_analysis(db, project)
        if not result:
            fail(409, "ANALYSIS_REQUIRED", "Run analysis before generating a plan.")
        ensure_fresh(db, user, project, result)
        version = (db.scalar(select(func.max(Plan.version)).where(Plan.project_id == project.id)) or 0) + 1
        payload = {**make_plan(result.report), "project_id": project.id, "project_name": project.name,
                   "analysis_id": result.id, "version": version}
        if not payload["blockers"]:
            try:
                files, digest = prepare(checked_project_path(db, user, project), payload)
                payload["deployment_context_hash"] = digest
                payload["deployment_dockerfile"] = files["Dockerfile"].decode()
            except ContextError as exc:
                payload["deployment_blocker"] = str(exc)
        supersede(db, project)
        plan = Plan(project_id=project.id, analysis_id=result.id, version=version, plan_json=payload,
                    status="blocked" if payload["blockers"] else "ready",
                    plan_hash=sha256(canonical_json(payload).encode()).hexdigest())
        db.add(plan)
        db.flush()
        audit(db, user, "plan.create", plan.id)
        db.commit()
        return plan_json(db, plan)


def owned_plan(db: Session, user: User, plan_id: str):
    plan = db.get(Plan, plan_id)
    if not plan:
        fail(404, "NOT_FOUND", "Plan not found.")
    return plan, owned_project(db, user, plan.project_id)


@router.get("/plans/{plan_id}")
def get_plan(plan_id: str, db: DB, user: Owner):
    plan, _ = owned_plan(db, user, plan_id)
    return plan_json(db, plan)


@router.get("/plans/{plan_id}/dockerfile-preview")
def preview_dockerfile(plan_id: str, db: DB, user: Owner):
    plan, _ = owned_plan(db, user, plan_id)
    if sha256(canonical_json(plan.plan_json).encode()).hexdigest() != plan.plan_hash:
        fail(409, "PLAN_HASH_MISMATCH", "Generate a new plan before reviewing its Dockerfile.")
    dockerfile = plan.plan_json.get("deployment_dockerfile") or dockerfile_proposal(plan.plan_json)
    return {"dockerfile": dockerfile, "dockerignore": IGNORE if dockerfile else None}


@router.post("/plans/{plan_id}/approve", dependencies=CSRF)
def approve(plan_id: str, body: DecisionBody, db: DB, user: Owner):
    with write_lock:
        plan, project = owned_plan(db, user, plan_id)
        if body.plan_hash != plan.plan_hash or sha256(canonical_json(plan.plan_json).encode()).hexdigest() != plan.plan_hash:
            fail(409, "PLAN_HASH_MISMATCH", "Review the current plan again.")
        if plan.status != "ready":
            fail(409, "PLAN_" + plan.status.upper(), "This plan cannot be approved.")
        ensure_fresh(db, user, project, db.get(Analysis, plan.analysis_id))
        approval = db.scalar(select(Approval).where(Approval.plan_id == plan.id))
        if approval is None:
            approval = Approval(plan_id=plan.id, user_id=user.id, plan_hash=plan.plan_hash)
            db.add(approval)
            audit(db, user, "plan.approve", plan.id)
            db.commit()
        return {"approval_id": approval.id, "plan_hash": plan.plan_hash}


@router.post("/plans/{plan_id}/reject", dependencies=CSRF)
def reject(plan_id: str, body: DecisionBody, db: DB, user: Owner):
    with write_lock:
        plan, _ = owned_plan(db, user, plan_id)
        if body.plan_hash != plan.plan_hash:
            fail(409, "PLAN_HASH_MISMATCH", "Review the current plan again.")
        if plan.status == "superseded":
            fail(409, "PLAN_SUPERSEDED", "Review the current plan instead.")
        if plan.status != "rejected":
            plan.status = "rejected"
            plan.rejected_at = _now()
            audit(db, user, "plan.reject", plan.id)
            db.commit()
        return {"status": plan.status}
