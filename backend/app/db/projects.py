from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, JSON, String, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.models import _new_uuid, _now


class AllowedRoot(Base):
    __tablename__ = "allowed_roots"
    __table_args__ = (
        Index("uq_active_root", "owner_id", "canonical_path", unique=True,
              sqlite_where=text("revoked_at IS NULL")),
    )

    id: Mapped[str] = mapped_column(primary_key=True, default=_new_uuid)
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    canonical_path: Mapped[str] = mapped_column(String(collation="NOCASE"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ImportPreview(Base):
    __tablename__ = "import_root_previews"

    id: Mapped[str] = mapped_column(primary_key=True, default=_new_uuid)
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    root_id: Mapped[str | None] = mapped_column(ForeignKey("allowed_roots.id"))
    canonical_path: Mapped[str] = mapped_column()
    token_hash: Mapped[str] = mapped_column(unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Project(Base):
    __tablename__ = "projects"
    __table_args__ = (
        Index("uq_active_project", "owner_id", "source_path", unique=True,
              sqlite_where=text("archived_at IS NULL")),
    )

    id: Mapped[str] = mapped_column(primary_key=True, default=_new_uuid)
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    root_id: Mapped[str] = mapped_column(ForeignKey("allowed_roots.id"))
    name: Mapped[str] = mapped_column()
    source_path: Mapped[str] = mapped_column(String(collation="NOCASE"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    data_revision: Mapped[str | None] = mapped_column()


class Analysis(Base):
    __tablename__ = "analyses"

    id: Mapped[str] = mapped_column(primary_key=True, default=_new_uuid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    report: Mapped[dict] = mapped_column(JSON)
    fingerprint: Mapped[str] = mapped_column()


class Plan(Base):
    __tablename__ = "deployment_plans"
    __table_args__ = (UniqueConstraint("project_id", "version"),)

    id: Mapped[str] = mapped_column(primary_key=True, default=_new_uuid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    analysis_id: Mapped[str] = mapped_column(ForeignKey("analyses.id"))
    version: Mapped[int] = mapped_column()
    status: Mapped[str] = mapped_column()
    plan_hash: Mapped[str] = mapped_column()
    plan_json: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Approval(Base):
    __tablename__ = "approvals"
    __table_args__ = (UniqueConstraint("plan_id", "plan_hash"),)

    id: Mapped[str] = mapped_column(primary_key=True, default=_new_uuid)
    plan_id: Mapped[str] = mapped_column(ForeignKey("deployment_plans.id"))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    plan_hash: Mapped[str] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
