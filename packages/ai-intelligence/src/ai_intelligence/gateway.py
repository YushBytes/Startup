"""The only way to a model provider: retries, fallback, limits, the budget, and a record of every request."""

import logging
import random
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

import httpx2
from common_utils.correlation import current_correlation_id
from common_utils.logs import describe_exception
from common_utils.tracing import tracer
from opentelemetry.trace import SpanKind, Status, StatusCode
from prometheus_client import Counter, Histogram
from pydantic import BaseModel, ValidationError
from sqlalchemy import Engine, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from ai_intelligence import guard
from ai_intelligence.models import EMBEDDING_DIMENSIONS, AiCall
from ai_intelligence.ports import AiUnavailableError, Completion, InvalidOutputError, Prompt
from ai_intelligence.providers import ChatCompletionsProvider, GeminiProvider, Provider, ProviderError, Reply
from ai_intelligence.settings import AiSettings

log = logging.getLogger(__name__)

REQUESTS = Counter("ai_requests_total", "Requests to model providers", ["provider", "task", "outcome"])
COST = Counter("ai_cost_usd_total", "Cost of model providers in USD", ["provider", "task"])
DURATION = Histogram(
    "ai_request_duration_seconds",
    "Duration of requests to model providers",
    ["provider", "task"],
    buckets=(0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 40, 60, 120),
)

MAX_ATTEMPTS = 3
MAX_WAIT = 30.0  # seconds. Whoever needs a longer wait should come back later
EMBEDDING_VERSION = "1"  # raise it with GeminiProvider.PREFIX
REPAIR = (
    "\n\nYour previous answer was not accepted. The data has a list of what was wrong with it. "
    "Answer again, completely and in the requested format."
)


@dataclass(frozen=True)
class Route[P]:
    """A model at a provider, with its prices in USD per million tokens."""

    provider: P
    model: str
    input_price: float
    output_price: float = 0


class _Rejected(Exception):
    """The reply is not usable. The message names fields and error types, never values."""


class ProviderGateway:
    """`text` is tried in order. `by_task` replaces it for single tasks. Embeddings have one route and no fallback:
    vectors of different models cannot be compared. Without an engine there is no record and so no daily budget.
    """

    def __init__(
        self,
        engine: Engine | None,
        text: Sequence[Route[Provider]],
        embedding: Route[GeminiProvider] | None,
        *,
        daily_budget_usd: float,
        requests_per_minute: int,
        by_task: Mapping[str, Sequence[Route[Provider]]] | None = None,
    ) -> None:
        self._engine = engine
        self._text, self._by_task, self._embedding = text, by_task or {}, embedding
        self._budget = daily_budget_usd
        self._starts: deque[float] = deque(maxlen=requests_per_minute)
        self._lock = threading.Lock()

    def complete[T: BaseModel](self, prompt: Prompt[T], data: Mapping[str, str]) -> Completion[T]:
        for route in self._by_task.get(prompt.task, self._text):
            try:
                return Completion(self._answer(route, prompt, data), route.provider.name, route.model)
            except ProviderError as exc:
                log.warning("ai provider failed", extra={"task": prompt.task, "error": describe_exception(exc)})
        raise AiUnavailableError("no model provider answered")

    def embed(self, texts: Sequence[str], purpose: Literal["document", "query"]) -> list[list[float]]:
        route = self._embedding
        if route is None:
            raise AiUnavailableError("no embedding provider is configured")

        def check(reply: Reply) -> list[list[float]]:
            if reply.problem:
                raise _Rejected(reply.problem)
            return reply.vectors

        vectors: list[list[float]] = []
        for start in range(0, len(texts), GeminiProvider.MAX_BATCH):
            batch = [guard.redact(text) for text in texts[start : start + GeminiProvider.MAX_BATCH]]

            def send(batch: list[str] = batch) -> Reply:
                return route.provider.embed(route.model, batch, purpose, EMBEDDING_DIMENSIONS)

            try:
                vectors += self._request(route, f"embed_{purpose}", EMBEDDING_VERSION, send, check)
            except ProviderError as exc:
                log.warning("ai provider failed", extra={"task": "embed", "error": describe_exception(exc)})
                raise AiUnavailableError("the embedding provider did not answer") from None
            except _Rejected as exc:
                raise InvalidOutputError(str(exc)) from None
        return vectors

    def _answer[T: BaseModel](self, route: Route[Provider], prompt: Prompt[T], data: Mapping[str, str]) -> T:
        def check(reply: Reply) -> T:
            if reply.problem:
                raise _Rejected(reply.problem)
            if "\\u0000" in reply.text:  # PostgreSQL cannot store it
                raise _Rejected("text contains a NUL character")
            try:
                return prompt.output.model_validate_json(reply.text)
            except ValidationError as exc:
                errors = exc.errors(include_url=False, include_context=False, include_input=False)[:20]
                found = (f"{'.'.join(map(str, e['loc']))[:100]}: {e['type']}" for e in errors)
                raise _Rejected("\n".join(found)) from None

        schema = prompt.output.model_json_schema()

        def ask(instructions: str, sent: Mapping[str, str]) -> T:
            content = guard.fence(sent)  # redacts too
            return self._request(
                route,
                prompt.task,
                prompt.version,
                lambda: route.provider.complete(route.model, instructions, content, schema),
                check,
            )

        try:
            return ask(prompt.instructions, data)
        except _Rejected as exc:
            # Field names can come from the model, so the list travels as data and is not logged.
            problems = str(exc)
        try:
            return ask(prompt.instructions + REPAIR, {**data, "problems in the previous answer": problems})
        except _Rejected:
            raise InvalidOutputError(f"{prompt.task}: no valid answer from {route.model}") from None

    def _request[P: Provider, R](
        self, route: Route[P], task: str, version: str, send: Callable[[], Reply], check: Callable[[Reply], R]
    ) -> R:
        """One provider request, repeated when the provider is only busy. Each try is limited, paid and recorded."""
        attempt = 1
        while True:
            self._check_budget()
            self._wait_for_turn()
            reply = Reply(0)  # shortcut: a request that timed out may still be billed; compare with the invoice
            outcome = "error"
            start = time.perf_counter()
            with tracer.start_as_current_span(
                f"ai {task}", kind=SpanKind.CLIENT, record_exception=False, set_status_on_exception=False
            ) as span:
                try:
                    reply = send()
                    outcome = "invalid"
                    value = check(reply)
                    outcome = "ok"
                    return value
                except ProviderError as exc:
                    # The jitter keeps workers from coming back all at once.
                    backoff = 2 ** (attempt - 1) * random.uniform(0.5, 1)  # noqa: S311
                    delay = max(backoff, exc.retry_after or 0)
                    if not exc.retry or attempt == MAX_ATTEMPTS or delay > MAX_WAIT:
                        raise
                finally:
                    seconds = time.perf_counter() - start
                    span.set_attributes(
                        {
                            "ai.provider": route.provider.name,
                            "ai.model": route.model,
                            "ai.prompt_version": version,
                            "ai.outcome": outcome,
                            "ai.input_tokens": reply.input_tokens,
                            "ai.output_tokens": reply.output_tokens,
                        }
                    )
                    if outcome != "ok":
                        span.set_status(Status(StatusCode.ERROR))
                    self._record(route, task, version, outcome, reply, seconds)
            time.sleep(delay)
            attempt += 1

    def _check_budget(self) -> None:
        """Requests that run at the same moment can pass together, so a day may end slightly over the budget."""
        if self._engine is None:
            return
        midnight = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        spent = select(func.coalesce(func.sum(AiCall.cost_usd), 0)).where(AiCall.created_at >= midnight)
        try:
            with Session(self._engine) as session:
                total = float(session.execute(spent).scalar_one())
        except SQLAlchemyError as exc:
            log.error("ai budget could not be read", extra={"error": describe_exception(exc)})
            raise AiUnavailableError("the budget could not be checked") from None
        if total >= self._budget:
            raise AiUnavailableError("the daily budget is spent")

    def _wait_for_turn(self) -> None:
        with self._lock:
            now = time.monotonic()
            full = len(self._starts) == self._starts.maxlen
            turn = max(now, self._starts[0] + 60) if full else now
            if turn - now > MAX_WAIT:
                raise AiUnavailableError("too many requests to the model provider")
            self._starts.append(turn)
        if turn > now:
            time.sleep(turn - now)

    def _record[P: Provider](
        self, route: Route[P], task: str, version: str, outcome: str, reply: Reply, seconds: float
    ) -> None:
        name = route.provider.name
        cost = (reply.input_tokens * route.input_price + reply.output_tokens * route.output_price) / 1_000_000
        REQUESTS.labels(name, task, outcome).inc()
        COST.labels(name, task).inc(cost)
        DURATION.labels(name, task).observe(seconds)
        if self._engine is None:
            return
        try:
            # Its own transaction: the money is spent even when the caller's work is rolled back.
            with Session(self._engine) as session, session.begin():
                session.add(
                    AiCall(
                        provider=name,
                        model=route.model,
                        task=task,
                        prompt_version=version,
                        outcome=outcome,
                        input_tokens=reply.input_tokens,
                        output_tokens=reply.output_tokens,
                        cost_usd=round(cost, 6),
                        duration_ms=round(seconds * 1000),
                        correlation_id=current_correlation_id(),
                    )
                )
        except SQLAlchemyError as exc:  # the answer is paid for, so it is kept
            log.error("ai call was not recorded", extra={"task": task, "error": describe_exception(exc)})


def build_gateway(settings: AiSettings, engine: Engine | None) -> ProviderGateway:
    """Without keys it is built all the same, and every call raises AiUnavailableError."""
    http = httpx2.Client(timeout=settings.ai_timeout_seconds)
    text: list[Route[Provider]] = []
    embedding = None
    if settings.gemini_api_key:
        gemini = GeminiProvider(http, settings.gemini_api_key.get_secret_value())
        text.append(Route(gemini, settings.ai_model, settings.ai_input_price, settings.ai_output_price))
        embedding = Route(gemini, settings.embedding_model, settings.embedding_price)
    if settings.fallback_base_url and settings.fallback_api_key and settings.fallback_model:
        key = settings.fallback_api_key.get_secret_value()
        text.append(
            Route(
                ChatCompletionsProvider(http, settings.fallback_base_url, key),
                settings.fallback_model,
                settings.fallback_input_price or 0,
                settings.fallback_output_price or 0,
            )
        )
    return ProviderGateway(
        engine,
        text,
        embedding,
        daily_budget_usd=settings.ai_daily_budget_usd,
        requests_per_minute=settings.ai_requests_per_minute,
    )
