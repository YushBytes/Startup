"""Imports every module that defines tables, so Alembic sees the whole schema."""

from platform_ops import audit, moderation, notifications, outbox, search

__all__ = ["audit", "moderation", "notifications", "outbox", "search"]
