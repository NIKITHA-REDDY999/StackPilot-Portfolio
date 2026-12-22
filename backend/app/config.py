"""
Application settings loaded from environment variables.

All StackPilot variables are prefixed with STACKPILOT_.
The data directory defaults to %LOCALAPPDATA%\\StackPilot and must NOT be
placed inside the OneDrive-synced repo folder.
"""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _default_data_dir() -> Path:
    """
    Resolve the default data directory from the Windows LOCALAPPDATA
    environment variable, falling back to ~/AppData/Local if not set.
    """
    local_app_data = os.environ.get(
        "LOCALAPPDATA",
        str(Path.home() / "AppData" / "Local"),
    )
    return Path(local_app_data) / "StackPilot"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="STACKPILOT_",
        extra="ignore",
        env_file=".env",
        env_file_encoding="utf-8",
    )

    # ── Data root ────────────────────────────────────────────────────────────
    data_dir: Path = _default_data_dir()

    # ── API server ───────────────────────────────────────────────────────────
    api_host: str = "127.0.0.1"
    api_port: int = 8000

    # ── Frontend origin (used for CORS and cookie policy) ───────────────────
    public_origin: str = "http://127.0.0.1:3000"

    # ── Session ──────────────────────────────────────────────────────────────
    session_ttl_hours: int = 12
    launcher: bool = False
    boot_id: str = ""
    monitor_id: str = ""
    metric_retention_days: int = Field(7, ge=1, le=7)

    # ── Validators ───────────────────────────────────────────────────────────
    @field_validator("data_dir", mode="before")
    @classmethod
    def resolve_data_dir(cls, v: object) -> Path:
        return Path(str(v)).resolve()

    # ── Derived paths ────────────────────────────────────────────────────────
    @property
    def db_path(self) -> Path:
        return self.data_dir / "stackpilot.db"

    @property
    def db_url(self) -> str:
        return f"sqlite:///{self.db_path}"

    @property
    def secret_key_path(self) -> Path:
        return self.data_dir / "secret.key"

    @property
    def workspaces_dir(self) -> Path:
        return self.data_dir / "workspaces"

    # ── Helpers ──────────────────────────────────────────────────────────────
    def ensure_data_dir(self) -> None:
        """Create the data directory (and workspaces sub-dir) if absent."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.workspaces_dir.mkdir(parents=True, exist_ok=True)


# Single shared instance imported throughout the application.
settings = Settings()
