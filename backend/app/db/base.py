"""
SQLAlchemy declarative base shared by all ORM models.

Import Base here (not from models.py) to avoid circular imports when Alembic
env.py imports Base before any model is loaded.
"""

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Root declarative base for all StackPilot ORM models."""
