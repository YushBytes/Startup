"""Database conventions shared by every module: one metadata, named constraints, UTC timestamps."""

from datetime import datetime

from sqlalchemy import DateTime, Engine, MetaData, create_engine
from sqlalchemy.orm import DeclarativeBase

NAMING = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)
    type_annotation_map = {datetime: DateTime(timezone=True)}  # noqa: RUF012


def make_engine(url: str, *, pool_size: int = 10, statement_seconds: int = 0) -> Engine:
    """`statement_seconds` ends a query, or its wait for a lock, after that time. 0: as the server is set."""
    limit = f" -c statement_timeout={statement_seconds * 1000}" if statement_seconds else ""
    return create_engine(
        url,
        pool_pre_ping=True,
        hide_parameters=True,  # bound values would otherwise appear in error messages and logs
        pool_size=pool_size,
        connect_args={
            "options": f"-c timezone=UTC{limit}",
            "connect_timeout": 5,
        },
    )
