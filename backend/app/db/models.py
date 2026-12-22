"""
ORM models for Phase 1: users, sessions, audit_events.

Design rules (from DATABASE_DESIGN.md):
- Primary keys are UUID strings generated in the application.
- Timestamps are timezone-aware UTC (DateTime(timezone=True)).
- Foreign keys are declared and enforced (PRAGMA set in session.py).
- Secrets are never stored in plaintext — only hashes here.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


# ── Helpers ──────────────────────────────────────────────────────────────────

def _now() -> datetime:
    """Return the current UTC datetime (timezone-aware)."""
    return datetime.now(timezone.utc)


def _new_uuid() -> str:
    """Generate a new UUID4 string."""
    return str(uuid.uuid4())


# ── Models ───────────────────────────────────────────────────────────────────

class User(Base):
    """
    Registered StackPilot user.

    - username uniqueness is case-insensitive (store a normalised form).
    - password_hash uses bcrypt (cost factor 12, see core/security.py).
    - No email in the MVP; password recovery is a maintenance command.
    """

    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    username: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )

    # Relationships
    sessions: Mapped[list[UserSession]] = relationship(
        "UserSession", back_populates="user", cascade="all, delete-orphan"
    )
    audit_events: Mapped[list[AuditEvent]] = relationship(
        "AuditEvent", back_populates="user"
    )


class UserSession(Base):
    """
    Active login session.

    - token_hash is SHA-256 of the random cookie token.
      The cookie value is never stored; only its hash lives here.
    - Logout sets revoked_at; expired and revoked rows are skipped by queries.
    """

    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    user_id: Mapped[str] = mapped_column(
        String, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )
    revoked_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    boot_id: Mapped[str | None] = mapped_column(String, nullable=True)

    # Relationships
    user: Mapped[User] = relationship("User", back_populates="sessions")

    __table_args__ = (
        Index("ix_sessions_token_hash", "token_hash"),
        Index("ix_sessions_user_id", "user_id"),
    )


class AuditEvent(Base):
    """
    Append-only audit log. Rows are never updated or deleted by the application.

    - user_id is null for failed logins with an unknown username.
    - detail_json is small and redacted; it must never contain env values
      or file bodies.
    - result is one of: 'ok', 'denied', 'error'.
    """

    __tablename__ = "audit_events"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    user_id: Mapped[Optional[str]] = mapped_column(
        String, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    action: Mapped[str] = mapped_column(String, nullable=False)
    target_type: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    target_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    result: Mapped[str] = mapped_column(String, nullable=False)  # ok | denied | error
    detail_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )

    # Relationships
    user: Mapped[Optional[User]] = relationship("User", back_populates="audit_events")

    __table_args__ = (
        Index("ix_audit_events_created_at", "created_at"),
        Index("ix_audit_events_target", "target_type", "target_id"),
    )
