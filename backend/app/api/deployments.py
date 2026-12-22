"""Durable job state and owner-scoped Docker lifecycle for the local launcher."""

from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from http.client import HTTPConnection, HTTPException as HTTPTransportError
import logging
from sqlite3 import SQLITE_BUSY, SQLITE_LOCKED
from threading import Event, RLock, Thread
import time
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, StrictBool
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.api.projects import CSRF, DB, Owner, DecisionBody, audit, checked_project_path, fail, latest_plan, owned_plan, write_lock
from app.config import settings
from app.db.deployments import Deployment, RETIREMENT_PENDING
from app.db.models import AuditEvent, _now
from app.db.monitoring import MonitoringConfig
from app.db.projects import AllowedRoot, Approval, Plan, Project
from app.services.deployment_context import ContextError, prepare, tar_context
from app.services.local_docker import DockerError, LocalDocker, clean_log
from app.services.project_intelligence import canonical_json
from app.services.public_tunnels import TunnelDocker, public_health_path, public_tunnels

router = APIRouter(tags=["deployments"])
logger = logging.getLogger(__name__)
ACTIVE = {"queued", "building", "starting", "cancelling"}
DOCKER_STOPPED = {"created", "exited", "dead"}
jobs: dict[str, Event] = {}
operations = RLock()


def result(row: Deployment, project: Project, available=True):
    tunnel = public_tunnels.view(row, available and project.archived_at is None)
    uptime = max(0, int((datetime.now(timezone.utc) - tunnel.started_at).total_seconds())) if (
        tunnel and tunnel.status == "verified" and tunnel.started_at
    ) else None
    return {
        "id": row.id, "project_id": row.project_id, "project_name": project.name,
        "plan_id": row.plan_id, "status": row.status, "progress": row.progress,
        "host_port": row.host_port, "container_id": row.container_id, "image_id": row.image_id,
        "url": f"http://127.0.0.1:{row.host_port}/" if row.status == "running" and row.host_port and available else None,
        "runtime_available": available, "cleanup_pending": row.cleanup_pending, "error_code": row.error_code,
        "replaces_id": row.replaces_id,
        "public_access": ({"status": tunnel.status, "detail": tunnel.detail,
                           "url": tunnel.url if tunnel.status == "verified" else None,
                           "uptime_seconds": uptime} if tunnel else None),
        "created_at": row.created_at.replace(tzinfo=timezone.utc),
        "updated_at": row.updated_at.replace(tzinfo=timezone.utc),
    }


def rows_for(db, user):
    return select(Deployment, Project).join(Project, Project.id == Deployment.project_id).where(Project.owner_id == user.id)


def owned_deployment(db, user, deployment_id):
    pair = db.execute(rows_for(db, user).where(Deployment.id == deployment_id)).first()
    if not pair:
        fail(404, "DEPLOYMENT_NOT_FOUND", "Deployment not found.")
    return pair


def cleanup(db, row, docker):
    try:
        public_tunnels.suspend(row)
        if row.container_id and row.runtime_log is None:
            try:
                row.runtime_log = docker.logs(row.container_id)
                db.commit()
            except DockerError:
                pass
        docker.cleanup()
        if row.data_revision == row.id and row.progress < 100:
            docker.remove_data_copy(row.project_id)
    except DockerError:
        return False
    row.cleanup_pending = False
    row.container_id = None
    row.host_port = None
    row.image_id = None
    if row.status == "removing":
        row.status = "removed"
    db.commit()
    return True


def schedule_cleanup(db, row):
    factory = sessionmaker(bind=db.get_bind())
    identifier = row.id

    def work():
        try:
            with factory() as session:
                cleanup(session, session.get(Deployment, identifier), LocalDocker(identifier))
        finally:
            with operations:
                jobs.pop(identifier, None)

    jobs[identifier] = Event()
    Thread(target=work, daemon=True).start()


def reconcile(db, row):
    docker = LocalDocker(row.id)
    if row.id in jobs:
        return True
    if row.status in ACTIVE:
        row.error_code = "DEPLOYMENT_INTERRUPTED"
        row.status = "failed"
        row.cleanup_pending = True
        db.commit()
    if row.cleanup_pending:
        schedule_cleanup(db, row)
        return False
    if row.container_id and row.status in {"running", "stopping", "stopped", "exited"}:
        try:
            state, port = docker.info(row.container_id, row.app_port)
            if row.status == "stopping":
                if state in DOCKER_STOPPED:
                    finish_stop(db, row)
                return True
            if state == "running":
                status = "running"
            else:
                status = "stopped" if row.status == "stopped" else "exited"
                port = None
            if (status, port) != (row.status, row.host_port):
                row.status, row.host_port = status, port
                commit_deployment_state(db)
        except DockerError as exc:
            if exc.code != "DOCKER_RESOURCE_MISSING":
                return False
            try:
                if docker.container_exists(row.container_id):
                    return False
            except DockerError:
                return False
            if row.status == "stopping" or db.scalar(select(Deployment.id).where(
                Deployment.replaces_id == row.id, Deployment.error_code == RETIREMENT_PENDING
            ).limit(1)):
                mark_missing_container(row)
                clear_retirement_warnings(db, row)
                commit_deployment_state(db)
                return False
            row.status, row.error_code = "failed", "DOCKER_RESOURCE_MISSING"
            row.cleanup_pending = True
            db.commit()
            schedule_cleanup(db, row)
            return False
    return True


def commit_deployment_state(db):
    try:
        db.commit()
    except OperationalError as exc:
        db.rollback()
        sqlite_code = getattr(exc.orig, "sqlite_errorcode", 0)
        if (sqlite_code & 0xFF) in {SQLITE_BUSY, SQLITE_LOCKED}:
            fail(503, "DEPLOYMENT_DATABASE_BUSY", "StackPilot is saving another change. Refresh and try again.")
        raise


def mark_missing_container(row):
    row.status, row.error_code = "failed", "DOCKER_RESOURCE_MISSING"
    row.container_id, row.host_port = None, None


def clear_retirement_warnings(db, row):
    for replacement in db.scalars(select(Deployment).where(Deployment.replaces_id == row.id,
                                                           Deployment.error_code == RETIREMENT_PENDING)):
        replacement.error_code = None


def finish_stop(db, row):
    owner_id = db.scalar(select(Project.owner_id).where(Project.id == row.project_id))
    row.status, row.host_port = "stopped", None
    db.add(AuditEvent(user_id=owner_id, action="deployment.stop", target_id=row.id, result="ok"))
    clear_retirement_warnings(db, row)
    commit_deployment_state(db)


def begin_stop(db, row, owner_id):
    # Save intent before Docker can exit, even when its reply is lost.
    row.status = "stopping"
    db.add(AuditEvent(user_id=owner_id, action="deployment.stop_requested", target_id=row.id, result="ok"))
    commit_deployment_state(db)


@contextmanager
def monitoring_write_guard():
    # The collector must not wait behind a long lifecycle operation.
    acquired = operations.acquire(blocking=False)
    try:
        yield acquired
    finally:
        if acquired:
            operations.release()


def reconcile_pending_stop(db, deployment_id):
    with monitoring_write_guard() as acquired:
        if not acquired:
            return
        row = db.get(Deployment, deployment_id)
        if row and row.status == "stopping":
            reconcile(db, row)
        elif row and row.status == "running" and row.error_code == RETIREMENT_PENDING:
            # The healthy replacement remains available while the previous
            # Docker stop is uncertain. Only retry while it still answers.
            try:
                if row.public_requested:
                    check = public_tunnels.prepare(row, False, public_health_path(db, row.id))
                    if not check:
                        return
                    public_tunnels.check(*check, operations)
                    if public_tunnels.view(row).status != "verified":
                        return
                else:
                    wait_http(LocalDocker(row.id), row, Event(), timeout=3)
                complete_handoff(db, row)
            except DockerError:
                pass


def stop_deployment(db, user, row, project):
    if row.status not in {"running", "stopping", "stopped"} or not row.container_id:
        fail(409, "INVALID_DEPLOYMENT_STATE", "This action is unavailable for the current state.")
    docker = LocalDocker(row.id)
    try:
        if row.status in {"stopping", "stopped"}:
            state, _ = docker.info(row.container_id, row.app_port)
            if state in DOCKER_STOPPED:
                public_tunnels.suspend(row)
                if row.status == "stopping":
                    finish_stop(db, row)
                return result(row, project)
        if row.status != "stopping":
            begin_stop(db, row, user.id)
        public_tunnels.suspend(row)
        docker.control("stop", row.container_id)
    except DockerError as exc:
        fail(503, exc.code, "Docker could not confirm the stop. Refresh to check the deployment status.")
    finish_stop(db, row)
    return result(row, project)


def wait_http(docker, row, cancel, *, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cancel.is_set():
            raise DockerError("CANCELLED")
        state, port = docker.info(row.container_id, row.app_port)
        if state not in {"running", "created", "restarting"}:
            raise DockerError("CONTAINER_EXITED")
        if state == "running" and port:
            connection = HTTPConnection("127.0.0.1", port, timeout=1)
            try:
                connection.request("GET", "/")
                if 200 <= connection.getresponse().status < 500:
                    return port
            except (OSError, HTTPTransportError):
                pass
            finally:
                connection.close()
        cancel.wait(0.6)
    raise DockerError("APP_START_TIMEOUT")


def retire_previous(db, previous):
    if not previous or not previous.container_id:
        return
    docker = LocalDocker(previous.id)
    try:
        state, _ = docker.info(previous.container_id, previous.app_port)
        if state in DOCKER_STOPPED:
            public_tunnels.suspend(previous)
            if previous.status == "stopping":
                finish_stop(db, previous)
            return
        if previous.status != "stopping":
            owner_id = db.scalar(select(Project.owner_id).where(Project.id == previous.project_id))
            begin_stop(db, previous, owner_id)
        public_tunnels.suspend(previous)
        try:
            docker.control("stop", previous.container_id)
        except DockerError:
            state, _ = docker.info(previous.container_id, previous.app_port)
            if state not in DOCKER_STOPPED:
                raise
        finish_stop(db, previous)
    except DockerError as exc:
        if exc.code != "DOCKER_RESOURCE_MISSING" or docker.container_exists(previous.container_id):
            raise
        # The exact previous container is gone. Keep its history and image
        # record, and let the known-good replacement finish its handoff.
        mark_missing_container(previous)


def complete_handoff(db, replacement):
    try:
        retire_previous(db, db.get(Deployment, replacement.replaces_id))
        if replacement.error_code == RETIREMENT_PENDING:
            replacement.error_code = None
            commit_deployment_state(db)
    except (DockerError, HTTPException, OperationalError):
        # A timeout does not prove the previous app is still running. Keep
        # the verified replacement and its durable warning for reconciliation.
        db.rollback()


def pause_for_data_copy(db, row, previous):
    docker = LocalDocker(previous.id)
    state, _ = docker.info(previous.container_id, previous.app_port)
    if state in DOCKER_STOPPED:
        return
    row.restore_previous = True
    db.commit()
    retire_previous(db, previous)
    if previous.status != "stopped":
        raise DockerError("PROJECT_DATA_COPY_UNSAFE")


def restore_previous(db, replacement):
    if not replacement.restore_previous:
        return
    previous = db.get(Deployment, replacement.replaces_id)
    if not previous or not previous.container_id:
        replacement.restore_previous = False
        db.commit()
        return
    docker = LocalDocker(previous.id)
    try:
        state, _ = docker.info(previous.container_id, previous.app_port)
    except DockerError as exc:
        if exc.code != "DOCKER_RESOURCE_MISSING" or docker.container_exists(previous.container_id):
            raise
        mark_missing_container(previous)
        replacement.restore_previous = False
        db.commit()
        return
    if state in DOCKER_STOPPED:
        docker.control("start", previous.container_id)
    previous.host_port = wait_http(docker, previous, Event())
    previous.status, previous.error_code = "running", None
    replacement.restore_previous = False
    db.commit()


def recover_replacements(factory):
    with monitoring_write_guard() as acquired:
        if not acquired:
            return
        with factory() as db:
            for current in db.scalars(select(Deployment).where(Deployment.rollback_recovery_id.is_not(None))).all():
                try:
                    recover_rollback(db, current)
                except (DockerError, OperationalError):
                    db.rollback()
            for row in db.scalars(select(Deployment).where(Deployment.restore_previous.is_(True))).all():
                if row.id in jobs:
                    continue
                try:
                    public_tunnels.suspend(row)
                    restore_previous(db, row)
                    reconcile(db, row)
                except (DockerError, OperationalError):
                    db.rollback()


def verify_replacement(db, row, cancel):
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline and not cancel.is_set():
        with operations:
            db.refresh(row)
            project = db.get(Project, row.project_id, populate_existing=True)
            root = db.get(AllowedRoot, project.root_id, populate_existing=True)
            if not row.public_requested or project.archived_at or not root or root.revoked_at:
                raise DockerError("PUBLIC_APPROVAL_REVOKED")
            check = public_tunnels.prepare(row, False, public_health_path(db, row.id), replacing=True)
            db.commit()
        if check:
            public_tunnels.check(*check, operations)
            with operations:
                state = public_tunnels.states.get(row.id)
                if state and state.status == "verified":
                    return
        cancel.wait(2)
    raise DockerError("CANCELLED" if cancel.is_set() else "PUBLIC_REPLACEMENT_UNVERIFIED")


def run_job(factory, deployment_id, archive, cancel):
    docker = LocalDocker(deployment_id)
    try:
        with factory() as db:
            row = db.get(Deployment, deployment_id)
            needs_public_check = bool(row.replaces_id and row.public_requested)

            def progress(status, amount):
                if cancel.is_set():
                    raise DockerError("CANCELLED")
                row.status, row.progress = status, amount
                db.commit()

            def log(value):
                if row.build_log != value:
                    row.build_log = value
                    db.commit()

            published = False
            try:
                progress("building", 10)
                row.image_id = docker.build(archive, cancel, log)
                progress("starting", 72)
                plan = db.get(Plan, row.plan_id)
                project = db.get(Project, row.project_id)
                previous = db.get(Deployment, row.replaces_id) if row.replaces_id else None
                data_enabled = plan.plan_json.get("persistent_data_dir") == "/stackpilot-data"
                prior_plan = db.get(Plan, previous.plan_id) if previous else None
                previous_uses_data = prior_plan and prior_plan.plan_json.get("persistent_data_dir") == "/stackpilot-data"
                if data_enabled:
                    with operations:
                        if previous_uses_data:
                            pause_for_data_copy(db, row, previous)
                        row.data_revision = row.id
                        db.commit()
                    if previous_uses_data or docker.saved_volume_exists(row.project_id, project.data_revision):
                        docker.copy_data(row.project_id, project.data_revision, plan.plan_json["language"], cancel)
                row.container_id = docker.create(row.image_id, row.app_port, row.project_id if data_enabled else None,
                                                 row.data_revision)
                db.commit()
                if cancel.is_set():
                    raise DockerError("CANCELLED")
                docker.control("start", row.container_id)
                port = wait_http(docker, row, cancel)
                if needs_public_check:
                    row.host_port = port
                    db.commit()
                    verify_replacement(db, row, cancel)
                # Promote only the candidate that passed all required checks.
                with operations:
                    db.refresh(row)
                    if cancel.is_set():
                        raise DockerError("CANCELLED")
                    if needs_public_check and not row.public_requested:
                        raise DockerError("PUBLIC_APPROVAL_REVOKED")
                    if row.replaces_id:
                        row.error_code = RETIREMENT_PENDING
                    if data_enabled:
                        project.data_revision = row.data_revision
                    row.restore_previous = False
                    row.host_port = port
                    progress("running", 100)
                    published = True
                    if row.replaces_id:
                        complete_handoff(db, row)
            except Exception as exc:
                db.rollback()
                if published:
                    logger.warning("Replacement handoff interrupted for %s (%s)", deployment_id, type(exc).__name__)
                    return
                if not isinstance(exc, DockerError):
                    logger.error("Deployment worker failed for %s (%s)", deployment_id, type(exc).__name__)
                row.error_code = exc.code if isinstance(exc, DockerError) else "DEPLOYMENT_FAILED"
                row.status = "cancelled" if row.error_code == "CANCELLED" else "failed"
                row.cleanup_pending = True
                db.commit()
                cleanup(db, row, docker)
                try:
                    with operations:
                        restore_previous(db, row)
                except (DockerError, OperationalError):
                    db.rollback()
    finally:
        with operations:
            jobs.pop(deployment_id, None)


class DeployRequest(DecisionBody):
    public_consent: StrictBool = False


def queue(db, user, plan_id, body, old=None):
    with write_lock, operations:
        plan, project = owned_plan(db, user, plan_id)
        if body.plan_hash != plan.plan_hash or sha256(canonical_json(plan.plan_json).encode()).hexdigest() != plan.plan_hash:
            fail(409, "PLAN_HASH_MISMATCH", "Review the current plan again.")
        if plan.status == "blocked":
            fail(409, "UNSUPPORTED_DEPLOYMENT", "Resolve the blockers in this plan before deploying.")
        if plan.status != "ready" or latest_plan(db, project).id != plan.id:
            fail(409, "STALE_PLAN", "An approved current plan is required.")
        if not db.scalar(select(Approval.id).where(Approval.plan_id == plan.id,
                                                    Approval.user_id == user.id,
                                                    Approval.plan_hash == plan.plan_hash)):
            fail(409, "PLAN_NOT_APPROVED", "Approve this plan before deploying.")
        if "deployment_context_hash" not in plan.plan_json:
            fail(409, "UNSUPPORTED_DEPLOYMENT", "Generate a deployment-compatible plan before deploying.")
        if body.public_consent and not settings.launcher:
            fail(409, "PUBLIC_LAUNCHER_REQUIRED", "Open StackPilot with Start-StackPilot.bat for public deployment.")
        try:
            entries, digest = prepare(checked_project_path(db, user, project), plan.plan_json)
        except ContextError as exc:
            fail(409, str(exc), "The current source cannot be snapshotted safely.")
        if digest != plan.plan_json["deployment_context_hash"]:
            fail(409, "STALE_PLAN", "Project inputs changed. Analyze, generate and approve a new plan.")
        if db.scalar(select(Deployment.id).where(
            Deployment.project_id == project.id,
            (Deployment.status == "stopping") | ((Deployment.status == "running") & (Deployment.error_code == RETIREMENT_PENDING)),
        ).limit(1)):
            fail(409, "DEPLOYMENT_BUSY", "Wait for the pending stop before deploying this project again.")
        if old:
            db.refresh(old)
        if old and (old.project_id != project.id or old.status not in {"running", "stopped", "exited"}):
            fail(409, "INVALID_DEPLOYMENT_STATE", "Only an existing runtime can be safely redeployed.")
        if old and db.scalar(select(Deployment.id).where(
            Deployment.project_id == project.id, Deployment.id != old.id,
            Deployment.status.in_(["running", "stopping"]),
        ).limit(1)):
            fail(409, "DEPLOYMENT_EXISTS", "Redeploy the current running application.")
        if old and old.data_revision != project.data_revision and db.get(Plan, old.plan_id).plan_json.get("persistent_data_dir"):
            fail(409, "DEPLOYMENT_DATA_INACTIVE", "Redeploy the version that holds the project's active data.")
        if not old and db.scalar(select(Deployment.id).where(
            Deployment.project_id == project.id, Deployment.status.in_(["running", "stopped", "exited"])
        )):
            fail(409, "DEPLOYMENT_EXISTS", "Use redeploy or remove the existing container first.")
        if db.scalar(select(Deployment.id).where(
            Deployment.project_id == project.id,
            Deployment.restore_previous.is_(True) | Deployment.rollback_recovery_id.is_not(None),
        ).limit(1)):
            fail(409, "REPLACEMENT_IN_PROGRESS", "Wait for StackPilot to restore this project's previous deployment.")
        for pending in db.scalars(select(Deployment).where(
            Deployment.status.in_(ACTIVE) | Deployment.cleanup_pending
        )).all():
            if pending.id not in jobs:
                reconcile(db, pending)
            if pending.id in jobs or pending.cleanup_pending:
                fail(409, "DEPLOYMENT_BUSY", "Wait for the active deployment or its cleanup.")
        identifier = uuid4().hex
        docker = LocalDocker(identifier)
        try:
            docker.check()
            if body.public_consent:
                TunnelDocker(identifier).installed()
        except DockerError as exc:
            if exc.code == "PUBLIC_IMAGE_MISSING":
                fail(503, exc.code, "The approved Cloudflare image must be available before public deployment.")
            if exc.code == "DOCKER_TIMEOUT":
                fail(503, exc.code, "Docker took too long to respond. Wait for Docker Desktop and try again.")
            fail(503, exc.code, "A reachable local Docker Engine in Linux mode is required.")
        row = Deployment(id=identifier, project_id=project.id, plan_id=plan.id,
                         app_port=plan.plan_json["container_port"], status="queued",
                         public_requested=True if body.public_consent else None,
                         replaces_id=old.id if old else None)
        db.add(row)
        audit(db, user, "deployment.queue", identifier)
        if body.public_consent:
            audit(db, user, "deployment.public_consent", identifier)
        try:
            old_config = db.get(MonitoringConfig, old.id) if old else None
            if old_config:
                db.flush([row])
                db.add(MonitoringConfig(deployment_id=row.id, values=dict(old_config.values)))
            db.commit()
        except IntegrityError:
            db.rollback()
            fail(409, "DEPLOYMENT_BUSY", "Another build is already active.")
        cancel = Event()
        jobs[identifier] = cancel
        thread = Thread(target=run_job, daemon=True, args=(
            sessionmaker(bind=db.get_bind()), identifier, tar_context(entries, identifier), cancel
        ))
        queued = result(row, project)
        thread.start()
        return queued


@router.post("/plans/{plan_id}/deploy", status_code=202, dependencies=CSRF)
def deploy(plan_id: str, body: DeployRequest, db: DB, user: Owner):
    return queue(db, user, plan_id, body)


@router.get("/deployments")
def list_deployments(db: DB, user: Owner):
    with operations:
        values = db.execute(rows_for(db, user).order_by(Deployment.created_at.desc()).limit(100)).all()
        return [result(row, project, reconcile(db, row)) for row, project in values]


@router.get("/deployments/summary")
def deployment_summary(db: DB, user: Owner):
    grouped = dict(db.execute(select(Deployment.status, func.count(Deployment.id))
                              .join(Project, Project.id == Deployment.project_id)
                              .where(Project.owner_id == user.id).group_by(Deployment.status)).all())
    successful = db.scalar(select(func.count(Deployment.id)).join(Project, Project.id == Deployment.project_id)
                           .where(Project.owner_id == user.id, Deployment.progress == 100))
    return {"running": grouped.get("running", 0), "failed": grouped.get("failed", 0),
            "successful": successful}


@router.get("/deployments/{deployment_id}")
def deployment(deployment_id: str, db: DB, user: Owner):
    with operations:
        row, project = owned_deployment(db, user, deployment_id)
        return result(row, project, reconcile(db, row))


@router.get("/deployments/{deployment_id}/logs")
def deployment_logs(deployment_id: str, db: DB, user: Owner):
    row, _ = owned_deployment(db, user, deployment_id)
    runtime = row.runtime_log
    if row.container_id and not row.cleanup_pending:
        try:
            runtime = LocalDocker(row.id).logs(row.container_id)
        except DockerError:
            pass
    return {
        "build": clean_log(row.build_log),
        "runtime": clean_log(runtime) if runtime is not None else None,
    }


@router.get("/deployments/{deployment_id}/usage")
def deployment_usage(deployment_id: str, db: DB, user: Owner):
    row, _ = owned_deployment(db, user, deployment_id)
    if row.status != "running" or not row.container_id:
        fail(409, "INVALID_DEPLOYMENT_STATE", "Resource usage is available for running containers.")
    try:
        return LocalDocker(row.id).usage(row.container_id)
    except (DockerError, ValueError, KeyError):
        fail(503, "DOCKER_STATS_UNAVAILABLE", "Docker did not return resource usage.")


@router.post("/deployments/{deployment_id}/redeploy", status_code=202, dependencies=CSRF)
def redeploy(deployment_id: str, body: DeployRequest, db: DB, user: Owner):
    row, project = owned_deployment(db, user, deployment_id)
    plan = latest_plan(db, project)
    if not plan:
        fail(409, "PLAN_NOT_APPROVED", "Generate and approve a plan before redeploying.")
    return queue(db, user, plan.id, body, row)


@router.get("/deployments/{deployment_id}/history")
def deployment_history(deployment_id: str, db: DB, user: Owner):
    current, project = owned_deployment(db, user, deployment_id)
    history = db.execute(select(Deployment, Plan).join(Plan, Plan.id == Deployment.plan_id)
                         .where(Deployment.project_id == current.project_id)
                         .order_by(Deployment.created_at.desc()).limit(100))
    return [{**result(row, project, available=False), "plan_version": plan.version,
             "plan_hash": plan.plan_hash, "source_snapshot": plan.plan_json.get("deployment_context_hash")}
            for row, plan in history]


class RollbackRequest(BaseModel):
    target: str
    confirmed: Literal[True]
    restore_older_data: StrictBool = False


def require_no_replacement(db, project_id, *, require_retired=False):
    pending = Deployment.status.in_(ACTIVE) | Deployment.restore_previous
    if require_retired:
        pending = pending | ((Deployment.status == "running") & (Deployment.error_code == RETIREMENT_PENDING))
    if db.scalar(select(Deployment.id).where(Deployment.project_id == project_id,
                                            (Deployment.replaces_id.is_not(None) & pending)
                                            | Deployment.rollback_recovery_id.is_not(None)).limit(1)):
        fail(409, "REPLACEMENT_IN_PROGRESS", "Wait for the replacement handoff, or cancel its build if it is still running.")


def recover_rollback(db, current):
    older = db.get(Deployment, current.rollback_recovery_id)
    if older and older.container_id:
        docker = LocalDocker(older.id)
        try:
            if docker.info(older.container_id, older.app_port)[0] not in DOCKER_STOPPED:
                public_tunnels.suspend(older)
                try:
                    docker.control("stop", older.container_id)
                except DockerError:
                    pass
                if docker.info(older.container_id, older.app_port)[0] not in DOCKER_STOPPED:
                    raise DockerError("ROLLBACK_CLEANUP_PENDING")
            older.status, older.host_port, older.error_code = "stopped", None, None
        except DockerError as exc:
            if exc.code != "DOCKER_RESOURCE_MISSING" or docker.container_exists(older.container_id):
                raise
            mark_missing_container(older)
    docker = LocalDocker(current.id)
    try:
        if docker.info(current.container_id, current.app_port)[0] in DOCKER_STOPPED:
            docker.control("start", current.container_id)
        current.host_port = wait_http(docker, current, Event())
        current.status, current.error_code = "running", None
    except DockerError as exc:
        if exc.code == "DOCKER_RESOURCE_MISSING" and not docker.container_exists(current.container_id):
            mark_missing_container(current)
        else:
            if docker.info(current.container_id, current.app_port)[0] not in DOCKER_STOPPED:
                try:
                    docker.control("stop", current.container_id)
                except DockerError:
                    pass
                if docker.info(current.container_id, current.app_port)[0] not in DOCKER_STOPPED:
                    raise
            current.status, current.host_port, current.error_code = "exited", None, "ROLLBACK_RECOVERY_FAILED"
    current.rollback_recovery_id = None
    db.commit()


@router.post("/deployments/{deployment_id}/rollback", dependencies=CSRF)
def rollback(deployment_id: str, body: RollbackRequest, db: DB, user: Owner):
    with operations:
        current, project = owned_deployment(db, user, deployment_id)
        previous, _ = owned_deployment(db, user, body.target)
        require_no_replacement(db, project.id, require_retired=True)
        checked_project_path(db, user, project)
        if (current.project_id != previous.project_id or previous.created_at >= current.created_at
                or previous.status not in {"stopped", "exited"} or current.status != "running"
                or not previous.image_id or not previous.container_id or previous.progress != 100
                or not current.container_id or any(row.id in jobs or row.cleanup_pending for row in (current, previous))):
            fail(409, "ROLLBACK_UNAVAILABLE", "The previous verified deployment artifact is unavailable.")
        docker = LocalDocker(previous.id)
        changed = False
        paused_current = False
        current_plan = db.get(Plan, current.plan_id)
        previous_plan = db.get(Plan, previous.plan_id)
        previous_has_data = previous_plan.plan_json.get("persistent_data_dir") == "/stackpilot-data"
        current_has_data = current_plan.plan_json.get("persistent_data_dir") == "/stackpilot-data"
        same_data = previous_has_data and current_has_data and previous.data_revision == current.data_revision
        if previous_has_data and previous.data_revision != project.data_revision and not body.restore_older_data:
            fail(409, "RESTORE_OLDER_DATA_CONSENT_REQUIRED", "Confirm switching to the older data copy before rolling back.")
        current_docker = LocalDocker(current.id)
        try:
            docker.require_owned("image", previous.image_id)
            docker.require_owned("container", previous.container_id)
            if docker._metadata("container", previous.container_id, "{{.Image}}") != previous.image_id:
                fail(409, "ROLLBACK_ARTIFACT_MISMATCH", "The previous container image does not match the verified artifact.")
            if same_data:
                current.rollback_recovery_id = previous.id
                begin_stop(db, current, user.id)
                public_tunnels.suspend(current)
                current_docker.control("stop", current.container_id)
                paused_current = True
            changed = True
            docker.control("start", previous.container_id)
            port = wait_http(docker, previous, Event())
            if not paused_current:
                public_tunnels.suspend(current)
                current_docker.control("stop", current.container_id)
        except DockerError as exc:
            previous_stopped = not changed
            if changed:
                try:
                    docker.control("stop", previous.container_id)
                except DockerError:
                    pass
                try:
                    previous_stopped = docker.info(previous.container_id, previous.app_port)[0] in DOCKER_STOPPED
                except DockerError:
                    pass
                if not previous_stopped:
                    previous.error_code = "ROLLBACK_CLEANUP_PENDING"
                    db.commit()
            if paused_current and previous_stopped:
                try:
                    current_docker.control("start", current.container_id)
                    current.host_port = wait_http(current_docker, current, Event())
                    current.status, current.rollback_recovery_id = "running", None
                    db.commit()
                except DockerError:
                    current.error_code = "ROLLBACK_CLEANUP_PENDING"
                    db.commit()
            fail(503, exc.code, "Docker could not roll back to the previous artifact.")
        previous.status, previous.host_port, previous.error_code = "running", port, None
        if previous.public_requested:
            previous.public_requested = False
        if previous_has_data:
            project.data_revision = previous.data_revision
        current.status, current.host_port = "stopped", None
        current.rollback_recovery_id = None
        audit(db, user, "deployment.rollback", previous.id)
        db.commit()
        return result(previous, project)


@router.post("/deployments/{deployment_id}/actions/{action}", dependencies=CSRF)
def lifecycle(deployment_id: str, action: Literal["start", "stop", "restart", "cancel", "remove"],
              db: DB, user: Owner):
    with operations:
        row, project = owned_deployment(db, user, deployment_id)
        if action != "cancel":
            require_no_replacement(db, project.id, require_retired=action == "start")
        if action == "cancel":
            if row.status not in ACTIVE or row.id not in jobs:
                fail(409, "INVALID_DEPLOYMENT_STATE", "There is no active deployment to cancel.")
            jobs[row.id].set()
            row.status = "cancelling"
        elif row.id in jobs:
            fail(409, "DEPLOYMENT_BUSY", "Wait for the current deployment operation.")
        elif action == "stop":
            return stop_deployment(db, user, row, project)
        elif action == "remove":
            row.status, row.cleanup_pending = "removing", True
            db.commit()
            schedule_cleanup(db, row)
        else:
            docker = LocalDocker(row.id)
            if action == "start" and row.status == "stopping":
                reconcile(db, row)
            allowed = {"start": {"stopped", "exited"}, "restart": {"running"}}
            if row.status not in allowed[action] or not row.container_id:
                fail(409, "INVALID_DEPLOYMENT_STATE", "This action is unavailable for the current state.")
            if action == "start" and db.scalar(select(Deployment.id).where(
                Deployment.project_id == project.id, Deployment.id != row.id,
                Deployment.status.in_(["running", "stopping"]),
            ).limit(1)):
                fail(409, "DEPLOYMENT_EXISTS", "Stop the current version before starting another.")
            if (action == "start" and row.data_revision != project.data_revision
                    and db.get(Plan, row.plan_id).plan_json.get("persistent_data_dir")):
                fail(409, "DEPLOYMENT_DATA_INACTIVE", "Use rollback to confirm switching to this older data copy.")
            try:
                checked_project_path(db, user, project)
                public_tunnels.suspend(row)
                docker.control(action, row.container_id)
                row.host_port = wait_http(docker, row, Event())
                row.status = "running"
                if row.error_code != RETIREMENT_PENDING:
                    row.error_code = None
            except DockerError as exc:
                if exc.code in {"APP_START_TIMEOUT", "CONTAINER_EXITED"}:
                    # Preserve the container and its logs after a failed restart.
                    row.status, row.host_port = "exited", None
                    if row.error_code != RETIREMENT_PENDING:
                        row.error_code = exc.code
                    db.commit()
                fail(503, exc.code, "Docker could not complete this operation.")
        audit(db, user, f"deployment.{action}", row.id)
        if action == "restart":
            row.updated_at = _now()
        db.commit()
        return result(row, project)


@router.post("/deployments/{deployment_id}/public-access/{action}", dependencies=CSRF)
def public_access(deployment_id: str, action: Literal["stop", "restart"], db: DB, user: Owner):
    with operations:
        row, project = owned_deployment(db, user, deployment_id)
        if row.public_requested is None or (action == "restart" and (
            not row.public_requested or row.status != "running" or project.archived_at is not None
        )):
            fail(409, "PUBLIC_ACCESS_INACTIVE", "This deployment has no active public approval.")
        if action == "stop":
            row.public_requested = False
            audit(db, user, "deployment.public_stop", row.id)
            commit_deployment_state(db)
        try:
            public_tunnels.suspend(row)
        except DockerError as exc:
            fail(503, exc.code, "Docker did not confirm public access stopped. StackPilot will retry revocation if requested.")
        if action == "stop":
            row.public_requested = None
        else:
            audit(db, user, "deployment.public_restart", row.id)
        commit_deployment_state(db)
        return result(row, project)


@router.get("/deployments/{deployment_id}/public-access/logs")
def public_logs(deployment_id: str, db: DB, user: Owner):
    with operations:
        row, _ = owned_deployment(db, user, deployment_id)
        return {"events": list(public_tunnels.events.get(row.id, ()))}
