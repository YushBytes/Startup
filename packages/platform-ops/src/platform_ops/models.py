"""Imports every module that defines tables, so Alembic sees the whole schema."""

from platform_ops import analytics, audit, governance, moderation, notifications, outbox, periodic, search

__all__ = ["analytics", "audit", "governance", "moderation", "notifications", "outbox", "periodic", "search"]
