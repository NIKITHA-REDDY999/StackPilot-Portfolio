"""
Shared pytest fixtures for the StackPilot backend test suite.

Each test function gets:
  db_engine   — a fresh SQLite database in a temp directory (all tables created
                via Base.metadata.create_all, not Alembic migrations).
  db_session  — a plain SQLAlchemy Session connected to that engine.
  client      — a FastAPI TestClient with get_db overridden to use the temp DB.

The production database (%LOCALAPPDATA%\\StackPilot\\stackpilot.db) is never
touched during tests.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.db.base import Base
from app.db.session import get_db  # noqa: used as override key
from app.main import create_app


# ── SQLite pragma setup (matches production session.py) ──────────────────────

def _configure_sqlite(dbapi_connection: object, _record: object) -> None:
    cursor = dbapi_connection.cursor()  # type: ignore[union-attr]
    cursor.execute("PRAGMA foreign_keys = ON")
    cursor.execute("PRAGMA journal_mode = WAL")
    cursor.execute("PRAGMA busy_timeout = 5000")
    cursor.close()


# ── Fixtures ─────────────────────────────────────────────────────────────────

@pytest.fixture(scope="function")
def db_engine(tmp_path):
    """
    Fresh SQLite engine per test.
    Uses create_all (acceptable for tests per the architecture document).
    """
    url = f"sqlite:///{tmp_path / 'test_stackpilot.db'}"
    engine = create_engine(url, connect_args={"check_same_thread": False})
    event.listen(engine, "connect", _configure_sqlite)
    Base.metadata.create_all(engine)
    yield engine
    Base.metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture(scope="function")
def db_session(db_engine) -> Session:
    """
    Raw SQLAlchemy Session for seeding or inspecting test data directly.
    """
    factory = sessionmaker(bind=db_engine, autocommit=False, autoflush=False)
    session: Session = factory()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture(scope="function")
def client(db_engine):
    """
    FastAPI TestClient with get_db overridden to use the per-test SQLite DB.

    The TestClient enters the app lifespan (startup/shutdown) automatically,
    which calls settings.ensure_data_dir() — harmless in tests.
    """
    app = create_app()

    def _override_get_db():
        factory = sessionmaker(bind=db_engine, autocommit=False, autoflush=False)
        db: Session = factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db

    with TestClient(app) as test_client:
        yield test_client

    app.dependency_overrides.clear()
