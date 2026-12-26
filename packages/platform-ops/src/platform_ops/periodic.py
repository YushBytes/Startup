"""Recurring tasks. Any number of workers may run the scheduler; each task still runs once per interval."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from common_utils.db import Base
from sqlalchemy import Engine, func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Mapped, Session, mapped_column


class PeriodicRun(Base):
    __tablename__ = "periodic_runs"

    task: Mapped[str] = mapped_column(primary_key=True)
    succeeded_at: Mapped[datetime]


@dataclass(frozen=True)
class Task:
    name: str
    every: timedelta
    run: Callable[[Session], None]


def run_if_due(engine: Engine, task: Task) -> bool:
    """Run in the transaction that claims the interval, so a failed run is simply due again."""
    with Session(engine) as session, session.begin():
        claimed = session.scalar(
            insert(PeriodicRun)
            .values(task=task.name, succeeded_at=func.now())
            .on_conflict_do_update(
                index_elements=["task"],
                set_={"succeeded_at": func.now()},
                where=PeriodicRun.succeeded_at <= func.now() - task.every,
            )
            .returning(PeriodicRun.task)
        )
        if claimed is None:
            return False
        task.run(session)
        return True
