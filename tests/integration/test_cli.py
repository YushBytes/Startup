from collections.abc import Iterator
from uuid import uuid4

import pytest
from event_contracts.payloads import UserRef
from platform_ops import cli, outbox
from platform_ops.settings import PlatformSettings, get_settings
from platform_ops.worker import Consumer, PermanentError, drain, register
from pydantic import ValidationError
from sqlalchemy import Engine
from sqlalchemy.orm import Session


@pytest.fixture(autouse=True)
def fresh_settings() -> Iterator[None]:
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def fail(session: Session, event: object) -> None:
    raise PermanentError("bad row")


def test_dead_letters_are_listed_and_requeued_with_an_audit_entry(
    db: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    ours = Consumer("ours", frozenset({"user.registered"}), fail)
    register(db, [ours])
    with Session(db) as session, session.begin():
        outbox.publish(session, "user.registered", UserRef(user_id=uuid4()))
    drain(db, [ours])
    cli.main(["dead"])
    assert "PermanentError: bad row" in capsys.readouterr().out

    who = ["--operator", "asha", "--reason", "fixed the row"]
    cli.main(["requeue", "--consumer", "ours", *who])
    cli.main(["replay", "--consumer", "ours", "--since", "2020-01-01T00:00:00Z", *who])
    assert capsys.readouterr().out == "1 deliveries queued\n0 deliveries queued\n"
    with db.connect() as conn:
        rows = conn.exec_driver_sql("SELECT actor, action, reason FROM audit_log ORDER BY id").all()
    assert [tuple(r) for r in rows] == [
        ("cli:asha", "events.requeued", "fixed the row"),
        ("cli:asha", "events.replayed", "fixed the row"),
    ]


def test_changing_commands_need_an_operator_and_a_known_consumer(db: Engine) -> None:
    with pytest.raises(SystemExit):
        cli.main(["requeue", "--consumer", "ours"])
    with pytest.raises(SystemExit, match="unknown consumer"):
        cli.main(["requeue", "--consumer", "typo", "--operator", "a", "--reason", "b"])


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"analytics_pseudonym_key": "local-only-pseudonym-key"}, "analytics_pseudonym_key"),
        ({"core_adapter": "platform_ops.ports:NoCore"}, "core_adapter"),
        ({"public_base_url": "http://startup.example"}, "https"),
        ({"smtp_host": "mail", "smtp_starttls": False}, "smtp_starttls"),
        ({"search_ranking": "nope"}, "search_ranking"),
    ],
)
def test_unsafe_production_settings_are_refused(change: dict[str, object], message: str) -> None:
    good: dict[str, object] = {
        "app_env": "production",
        "database_url": "postgresql+psycopg://app:managed@db/startup",
        "core_adapter": "core_api.adapter:create",
        "public_base_url": "https://startup.example",
        "analytics_pseudonym_key": "a-managed-secret-value",
    }
    PlatformSettings(_env_file=None, **good)  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match=message):
        PlatformSettings(_env_file=None, **(good | change))  # type: ignore[arg-type]
