"""Imports every module that defines tables, so Alembic sees the whole schema."""

from platform_ops import outbox

__all__ = ["outbox"]
