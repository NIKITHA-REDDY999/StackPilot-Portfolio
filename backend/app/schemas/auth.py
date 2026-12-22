"""
Pydantic schemas for authentication endpoints.

Separated from ORM models per the architecture (SYSTEM_ARCHITECTURE.md §4).
All models use extra='forbid' to reject unexpected client fields.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ── Requests ──────────────────────────────────────────────────────────────────

class SetupRequest(_Strict):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=12, max_length=256)

    @field_validator("username")
    @classmethod
    def normalise_username(cls, v: str) -> str:
        return v.strip().lower()


class LoginRequest(_Strict):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)

    @field_validator("username")
    @classmethod
    def normalise_username(cls, v: str) -> str:
        return v.strip().lower()


# ── Responses ─────────────────────────────────────────────────────────────────

class UserOut(BaseModel):
    id: str
    username: str


class LoginResponse(BaseModel):
    user: UserOut


class MeResponse(BaseModel):
    id: str
    username: str
    local_session: bool = False
