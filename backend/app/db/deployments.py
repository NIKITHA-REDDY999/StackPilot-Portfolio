from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.models import _now

RETIREMENT_PENDING = "PREVIOUS_CONTAINER_NOT_STOPPED"


class Deployment(Base):
    __tablename__ = "deployments"
    __table_args__ = (
        Index("uq_deployment_builder", text("1"), unique=True,
              sqlite_where=text("status IN ('queued','building','starting','cancelling')")),
    )

    id: Mapped[str] = mapped_column(primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    plan_id: Mapped[str] = mapped_column(ForeignKey("deployment_plans.id"))
    replaces_id: Mapped[str | None] = mapped_column(ForeignKey("deployments.id"))
    status: Mapped[str] = mapped_column()
    progress: Mapped[int] = mapped_column(default=0)
    app_port: Mapped[int] = mapped_column()
    host_port: Mapped[int | None] = mapped_column()
    public_requested: Mapped[bool | None] = mapped_column(Boolean)
    data_revision: Mapped[str | None] = mapped_column()
    restore_previous: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    rollback_recovery_id: Mapped[str | None] = mapped_column()
    container_id: Mapped[str | None] = mapped_column()
    image_id: Mapped[str | None] = mapped_column()
    cleanup_pending: Mapped[bool] = mapped_column(Boolean, default=False)
    error_code: Mapped[str | None] = mapped_column()
    build_log: Mapped[str] = mapped_column(Text, default="")
    runtime_log: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)
