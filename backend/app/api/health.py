"""
GET /api/v1/health

No authentication required. Returns:
  {
    "api": "ok",
    "database": "ok" | "error",
    "container_runtime": "ok" | "unavailable",
    "setup_required": true | false
  }

- database:          verified with a lightweight query.
- container_runtime: "unavailable" in Phases 1–2 (Docker SDK added in Phase 3).
- setup_required:    true when the users table is empty (first-run wizard).
"""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.config import settings
from app.db.models import User
from app.db.session import get_db
from app.services.docker_status import docker_status

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])


@router.get("/system/docker")
def get_docker_status(_user: Annotated[User, Depends(get_current_user)]):
    return docker_status()


@router.get("/health")
def health(db: Session = Depends(get_db)) -> dict:
    # ── Database check ────────────────────────────────────────────────────────
    db_status = "ok"
    setup_required = False
    try:
        db.execute(text("SELECT 1"))
        setup_required = db.query(User).count() == 0
    except Exception:
        logger.exception("Health check: database error")
        db_status = "error"

    # ── Container runtime ─────────────────────────────────────────────────────
    # DockerRuntime is introduced in Phase 3. Until then the runtime is always
    # reported as unavailable; analysis and readiness still work without Docker.
    container_runtime = "unavailable"

    return {
        "api": "ok",
        "database": db_status,
        "container_runtime": container_runtime,
        "setup_required": setup_required,
        **({"local_session": True} if settings.boot_id else {}),
        **({"launch_id": settings.monitor_id} if settings.launcher and settings.monitor_id else {}),
    }
