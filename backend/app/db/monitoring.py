from typing import Any

from sqlalchemy import JSON, ForeignKey, Index, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class MonitoringConfig(Base):
    __tablename__ = "monitoring_config"

    deployment_id: Mapped[str] = mapped_column(ForeignKey("deployments.id", ondelete="CASCADE"), primary_key=True)
    values: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)


class MetricSample(Base):
    __tablename__ = "metric_samples"
    __table_args__ = (Index("ix_metric_samples_deployment_time", "deployment_id", "sampled_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    deployment_id: Mapped[str] = mapped_column(ForeignKey("deployments.id", ondelete="CASCADE"))
    sampled_at: Mapped[int] = mapped_column(index=True)
    data: Mapped[dict[str, Any]] = mapped_column(JSON)


class Incident(Base):
    __tablename__ = "incidents"
    __table_args__ = (
        Index("uq_incidents_active_condition", "deployment_id", "category", unique=True,
              sqlite_where=text("resolved_at IS NULL")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    deployment_id: Mapped[str] = mapped_column(ForeignKey("deployments.id", ondelete="CASCADE"), index=True)
    category: Mapped[str] = mapped_column()
    state: Mapped[str] = mapped_column()
    severity: Mapped[str] = mapped_column()
    detected_at: Mapped[int] = mapped_column()
    last_seen_at: Mapped[int] = mapped_column()
    resolved_at: Mapped[int | None] = mapped_column()
    diagnosis: Mapped[dict[str, Any]] = mapped_column(JSON)


class IncidentEvent(Base):
    __tablename__ = "incident_events"
    __table_args__ = (Index("ix_incident_events_incident_time", "incident_id", "occurred_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    incident_id: Mapped[int] = mapped_column(ForeignKey("incidents.id", ondelete="CASCADE"))
    occurred_at: Mapped[int] = mapped_column()
    action: Mapped[str] = mapped_column()
    notify: Mapped[bool] = mapped_column(default=False)
    read_at: Mapped[int | None] = mapped_column()
