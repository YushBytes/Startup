from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx2
import pytest
from ai_intelligence.gateway import ProviderGateway, Route
from ai_intelligence.models import AiCall
from ai_intelligence.ports import AiUnavailableError, InvalidOutputError, Prompt
from ai_intelligence.providers import GeminiProvider
from common_utils.correlation import correlation
from pydantic import BaseModel
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session


class Title(BaseModel):
    title: str


PROMPT = Prompt("title", "title-1", "Write a title.", Title)


def reply(answer: str = '{"title": "Kit"}') -> httpx2.Response:
    candidate = {"content": {"parts": [{"text": answer}]}, "finishReason": "STOP"}
    usage = {"promptTokenCount": 1000, "candidatesTokenCount": 100, "thoughtsTokenCount": 100}
    return httpx2.Response(200, json={"candidates": [candidate], "usageMetadata": usage})


def make(engine: Engine, *answers: httpx2.Response, budget: float = 1) -> ProviderGateway:
    left = list(answers)
    http = httpx2.Client(transport=httpx2.MockTransport(lambda _: left.pop(0)))
    route: Route[Any] = Route(GeminiProvider(http, "key"), "gemini-3.8-flash", 1.5, 7.5)
    return ProviderGateway(engine, [route], None, daily_budget_usd=budget, requests_per_minute=100)


def calls(engine: Engine) -> list[AiCall]:
    with Session(engine) as session:
        return list(session.scalars(select(AiCall).order_by(AiCall.created_at)))


def test_every_request_is_recorded(db: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("time.sleep", lambda _: None)
    correlation_id = uuid4()
    with correlation(correlation_id):
        make(db, httpx2.Response(503), reply("nonsense"), reply()).complete(PROMPT, {"readme": "secret plans"})
    rows = calls(db)
    assert [row.outcome for row in rows] == ["error", "invalid", "ok"]
    assert [float(row.cost_usd) for row in rows] == [0, 0.003, 0.003]
    last = rows[-1]
    assert (last.provider, last.model, last.task, last.prompt_version) == (
        "gemini",
        "gemini-3.8-flash",
        "title",
        "title-1",
    )
    assert (last.input_tokens, last.output_tokens, last.correlation_id) == (1000, 200, correlation_id)
    with db.connect() as conn:
        assert "secret plans" not in str(conn.execute(text("SELECT ai_calls::text FROM ai_calls")).all())


def test_budget(db: Engine) -> None:
    with Session(db) as session, session.begin():
        yesterday = datetime.now(UTC) - timedelta(days=1)
        session.add(
            AiCall(
                provider="gemini",
                model="m",
                task="title",
                prompt_version="1",
                outcome="ok",
                input_tokens=1,
                output_tokens=1,
                cost_usd=50,
                duration_ms=1,
                created_at=yesterday,
            )
        )
    gateway = make(db, reply("nonsense"), reply(), budget=0.003)
    # The invalid answer spent it, so there is not even a repair.
    with pytest.raises(AiUnavailableError, match="budget"):
        gateway.complete(PROMPT, {})
    assert len(calls(db)) == 2


def test_rollback_of_the_caller_keeps_the_record(db: Engine) -> None:
    with Session(db) as session:
        session.execute(text("SELECT 1"))
        with pytest.raises(InvalidOutputError):
            make(db, reply("no"), reply("no")).complete(PROMPT, {})
        session.rollback()
    assert [row.outcome for row in calls(db)] == ["invalid", "invalid"]


def test_failed_record_keeps_the_answer(db: Engine, caplog: pytest.LogCaptureFixture) -> None:
    with db.begin() as conn:
        conn.execute(text("ALTER TABLE ai_calls ADD CONSTRAINT refuse_all CHECK (false)"))
    try:
        assert make(db, reply()).complete(PROMPT, {}).value.title == "Kit"
    finally:
        with db.begin() as conn:
            conn.execute(text("ALTER TABLE ai_calls DROP CONSTRAINT refuse_all"))
    assert "ai call was not recorded" in caplog.text


def test_unreadable_budget_stops_calls(db: Engine) -> None:
    with db.begin() as conn:
        conn.execute(text("ALTER TABLE ai_calls RENAME TO ai_calls_away"))
    try:
        with pytest.raises(AiUnavailableError):
            make(db, reply()).complete(PROMPT, {})
    finally:
        with db.begin() as conn:
            conn.execute(text("ALTER TABLE ai_calls_away RENAME TO ai_calls"))
