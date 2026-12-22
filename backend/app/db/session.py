"""
SQLAlchemy engine and session factory.

The engine is created lazily on the first call to get_db() so that tests can
override get_db() without touching the production database or requiring the
data directory to exist. Tests supply their own engine via conftest.py.

SQLite pragmas set on every new connection:
  - PRAGMA foreign_keys = ON   — enforce FK constraints
  - PRAGMA journal_mode = WAL  — allow reads during writes (architecture D3)
  - PRAGMA busy_timeout = 5000 — wait 5 s before returning SQLITE_BUSY
"""

from __future__ import annotations

from typing import Generator

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker


# ── SQLite connection configuration ──────────────────────────────────────────

def _configure_sqlite_connection(dbapi_connection: object, _record: object) -> None:
    """Apply SQLite pragmas on every new raw connection."""
    cursor = dbapi_connection.cursor()  # type: ignore[union-attr]
    cursor.execute("PRAGMA foreign_keys = ON")
    cursor.execute("PRAGMA journal_mode = WAL")
    cursor.execute("PRAGMA busy_timeout = 5000")
    cursor.close()


def build_engine(url: str):
    """Create a configured SQLAlchemy engine for the given SQLite URL."""
    engine = create_engine(
        url,
        connect_args={"check_same_thread": False},
        hide_parameters=True,
    )
    event.listen(engine, "connect", _configure_sqlite_connection)
    return engine


def build_session_factory(engine) -> sessionmaker:
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


# ── Lazy production singleton ─────────────────────────────────────────────────
# Created on the first call to get_db() so imports don't trigger file I/O.

_engine = None
_SessionFactory: sessionmaker | None = None


def _get_session_factory() -> sessionmaker:
    global _engine, _SessionFactory
    if _engine is None:
        from app.config import settings
        _engine = build_engine(settings.db_url)
        _SessionFactory = build_session_factory(_engine)
    assert _SessionFactory is not None
    return _SessionFactory


# ── FastAPI dependency ────────────────────────────────────────────────────────

def get_db() -> Generator[Session, None, None]:
    """
    Yield a SQLAlchemy session and close it when the request finishes.
    Tests override this dependency via app.dependency_overrides[get_db].
    """
    factory = _get_session_factory()
    db: Session = factory()
    try:
        yield db
    finally:
        db.close()
