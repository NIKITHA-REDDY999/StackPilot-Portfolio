"""
FastAPI application factory.

Architecture decisions respected here:
- D2: FastAPI binds to 127.0.0.1 only (enforced in uvicorn startup, not here).
- D2: CORS allows only the Next.js origin (public_origin setting).
- D4: Session cookies are HttpOnly/SameSite=Lax (enforced in auth router, Milestone 2).
- API is versioned at /api/v1.
- Lifespan creates the data directory and logs startup. No DB tables are
  created here; Alembic manages the schema.
"""

from __future__ import annotations

import logging
import logging.config
import time
from contextlib import asynccontextmanager
import os
import re
from typing import AsyncGenerator
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import settings

logger = logging.getLogger(__name__)


# ── Logging ───────────────────────────────────────────────────────────────────

class UTCFormatter(logging.Formatter):
    converter = time.gmtime


def _configure_logging() -> None:
    """
    Structured stdout logging per the architecture (section 10).
    Format: timestamp  level  logger  message
    """
    logging.config.dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {
                "structured": {
                    "()": UTCFormatter,
                    "fmt": "%(asctime)s %(levelname)-8s %(name)s  %(message)s",
                    "datefmt": "%Y-%m-%dT%H:%M:%SZ",
                }
            },
            "handlers": {
                "stdout": {
                    "class": "logging.StreamHandler",
                    "formatter": "structured",
                    "stream": "ext://sys.stdout",
                }
            },
            "root": {"level": "INFO", "handlers": ["stdout"]},
        }
    )


# ── Lifespan ──────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """
    Application startup and shutdown.
    - Ensures the data directory exists before any request is handled.
    - Does NOT create database tables; Alembic manages the schema.
    """
    _configure_logging()
    settings.ensure_data_dir()
    logger.info(
        "StackPilot API starting  host=%s port=%s data_dir=%s",
        settings.api_host,
        settings.api_port,
        settings.data_dir,
    )
    collector = None
    lease = None
    tunnel_worker = None
    try:
        if settings.launcher and os.name == "nt":
            import msvcrt
            from app.api.deployments import jobs, monitoring_write_guard, operations, reconcile_pending_stop, recover_replacements
            from app.db.session import _get_session_factory
            from app.services.cloud_ai import migrate_windows_keys
            from app.services.monitoring import Collector
            from app.services.public_tunnels import public_tunnels

            migrate_windows_keys()
            lease = (settings.data_dir / "monitor.lock").open("a+b")
            lease.seek(0)
            try:
                msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                logger.info("Monitoring collector is already active or its lock is unavailable")
            else:
                marker = (settings.data_dir / f".monitor-{settings.monitor_id}.stop"
                          if re.fullmatch(r"[a-f0-9]{32}", settings.monitor_id) else None)
                collector = Collector(_get_session_factory(), marker, settings.metric_retention_days * 86400,
                                      reconcile_stop=reconcile_pending_stop, write_guard=monitoring_write_guard)
                collector.thread.start()
                tunnel_worker = public_tunnels.monitor(_get_session_factory(), operations, marker,
                                                       active_job=jobs.__contains__, recover=recover_replacements)
        yield
    finally:
        if tunnel_worker:
            stop, worker = tunnel_worker
            stop.set()
            worker.join(timeout=25)
        if collector:
            collector.stop.set()
            collector.thread.join(timeout=30)
        if lease:
            lease.close()
        logger.info("StackPilot API stopped")


# ── Validation error sanitiser ────────────────────────────────────────────────

def _sanitize_validation_errors(errors: list[dict]) -> list[dict]:
    """
    Strip sensitive and non-JSON-serialisable data from Pydantic error dicts
    before sending them to the client.

    Pydantic v2 includes an 'input' key in every error entry that holds the
    exact value that failed validation.  That value can be:
      - raw bytes (the entire request body) → not JSON-serialisable → 500 crash
      - a password string in plain text     → security violation
      - any other arbitrary Python object   → crash or information leakage

    We drop 'input' and 'url' (a Pydantic documentation link, not client-
    facing) entirely and only keep 'type', 'loc', and 'msg', which are safe
    strings and tuples.
    """
    _SAFE_KEYS = {"type", "loc", "msg"}
    safe: list[dict] = []
    for entry in errors:
        cleaned: dict = {}
        for key in _SAFE_KEYS:
            if key not in entry:
                continue
            value = entry[key]
            # 'loc' is a tuple of str/int — convert to list for JSON.
            if key == "loc":
                value = list(value)
            cleaned[key] = value
        safe.append(cleaned)
    return safe


# ── Application factory ───────────────────────────────────────────────────────

def create_app() -> FastAPI:
    """
    Build and return the FastAPI application.

    Called once at module load time (the `app` object below) and again in
    tests (each test gets a fresh app with dependency overrides).
    """
    app = FastAPI(
        title="StackPilot API",
        version="0.1.0",
        docs_url="/api/v1/docs",
        redoc_url="/api/v1/redoc",
        openapi_url="/api/v1/openapi.json",
        lifespan=lifespan,
    )

    # CORS — only the same-origin Next.js proxy is the supported path.
    # Allowing the public_origin here is defense-in-depth in case a request
    # reaches FastAPI directly; the main control is that FastAPI binds to
    # loopback only.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[settings.public_origin],
        allow_credentials=True,
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Content-Type", "X-StackPilot-Request"],
    )

    @app.middleware("http")
    async def local_boundary(request: Request, call_next):
        if settings.launcher:
            public = urlsplit(settings.public_origin)
            expected = {public.netloc, f"127.0.0.1:{public.port}", f"127.0.0.1:{settings.api_port}"}
            origin = request.headers.get("origin")
            bootstrap = request.url.path == "/api/v1/auth/bootstrap" and request.method == "POST"
            if (request.headers.get("host") not in expected
                    or request.headers.get("x-forwarded-host", request.headers.get("host")) not in expected):
                return JSONResponse(status_code=400, content={"error": {"code": "INVALID_HOST", "message": "Invalid local host."}})
            if origin is not None and origin != settings.public_origin and not (bootstrap and origin == "null"):
                return JSONResponse(status_code=403, content={"error": {"code": "INVALID_ORIGIN", "message": "Invalid local origin."}})
        return await call_next(request)

    # ── Error handlers — standard envelope: {"error": {"code", "message"}} ────
    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
        detail = exc.detail
        if isinstance(detail, dict) and "code" in detail:
            payload = {"error": detail}
        else:
            payload = {"error": {"code": "HTTP_ERROR", "message": str(detail)}}
        return JSONResponse(status_code=exc.status_code, content=payload)

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "Request validation failed.",
                    "fields": _sanitize_validation_errors(exc.errors()),
                }
            },
        )

    # ── Routers ───────────────────────────────────────────────────────────────
    from app.api.health import router as health_router
    from app.api.auth import router as auth_router
    from app.api.projects import router as projects_router
    from app.api.deployments import router as deployments_router
    from app.api.monitoring import router as monitoring_router
    from app.api.assistant import router as assistant_router

    app.include_router(health_router, prefix="/api/v1")
    app.include_router(auth_router, prefix="/api/v1")
    app.include_router(projects_router, prefix="/api/v1")
    app.include_router(deployments_router, prefix="/api/v1")
    app.include_router(monitoring_router, prefix="/api/v1")
    app.include_router(assistant_router, prefix="/api/v1")

    # Further routers added in later milestones.

    return app


# Module-level instance used by uvicorn and by TestClient in conftest.py.
app = create_app()
