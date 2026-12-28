"""The model providers. Nothing outside gateway.py uses these classes.

Error messages hold a status or an exception name, never a body: providers quote the request in their errors.
"""

import logging
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Literal, Protocol

import httpx2

# The client would otherwise log every address it calls.
logging.getLogger("httpx2").setLevel(logging.WARNING)

MAX_OUTPUT_TOKENS = 32_768  # with thinking; bounds what one runaway answer can cost
_BROKEN = (KeyError, IndexError, TypeError, ValueError, AttributeError, OverflowError)


class ProviderError(Exception):
    """No usable reply. `retry` says whether the same request may work a little later."""

    def __init__(self, message: str, *, retry: bool = False, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry, self.retry_after = retry, retry_after


@dataclass(frozen=True)
class Reply:
    """`problem` is set when the provider stopped before the answer was complete. It is still billed."""

    input_tokens: int
    output_tokens: int = 0
    text: str = field(default="", repr=False)
    vectors: list[list[float]] = field(default_factory=list, repr=False)
    problem: str = ""


class Provider(Protocol):
    name: str  # a metric label

    def complete(self, model: str, instructions: str, content: str, schema: dict[str, Any]) -> Reply: ...


# The JSON Schema keywords that Gemini documents. The gateway checks the others itself.
_KEYWORDS = {"type", "format", "title", "description", "enum", "minItems", "maxItems", "minimum", "maximum", "required"}


def simplify(schema: Any) -> Any:
    """Keep the part of a Pydantic schema that providers understand."""
    if not isinstance(schema, dict):
        return schema
    if "$ref" in schema:  # no other keyword may stand beside it
        return {"$ref": schema["$ref"]}
    kept: dict[str, Any] = {}
    for key, value in schema.items():
        if key in _KEYWORDS:
            kept[key] = value
        elif key == "const":
            kept["enum"] = [value]
        elif key in ("properties", "$defs"):  # the keys in here are names, not keywords
            kept[key] = {name: simplify(part) for name, part in value.items()}
        elif key in ("anyOf", "oneOf", "prefixItems"):
            kept[key] = [simplify(part) for part in value]
        elif key in ("items", "additionalProperties"):
            kept[key] = simplify(value)
    return kept


def _retry_after(value: str | None) -> float | None:
    """Seconds, or an HTTP date."""
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except ValueError:
            return None
        seconds = (when.replace(tzinfo=when.tzinfo or UTC) - datetime.now(UTC)).total_seconds()
    return max(0.0, seconds) if math.isfinite(seconds) else None


def _post(http: httpx2.Client, name: str, url: str, headers: Mapping[str, str], body: dict[str, Any]) -> Any:
    try:
        response = http.post(url, headers=headers, json=body)
    except httpx2.HTTPError as exc:
        timed_out = isinstance(exc, httpx2.TimeoutException)
        raise ProviderError(f"{name}: {type(exc).__name__}", retry=timed_out) from None
    status = response.status_code
    if status != 200:
        raise ProviderError(
            f"{name}: status {status}",
            retry=status == 429 or status >= 500,
            retry_after=_retry_after(response.headers.get("Retry-After")),
        )
    try:
        return response.json()
    except ValueError:
        raise ProviderError(f"{name}: the reply is not JSON") from None


class GeminiProvider:
    """The field names are from https://ai.google.dev/api/generate-content and https://ai.google.dev/api/embeddings,
    the embedding prefixes from https://ai.google.dev/gemini-api/docs/embeddings.
    """

    name = "gemini"
    MAX_BATCH = 100
    # gemini-embedding-2 has no task type: the text itself says what it is for. Changing these needs a rebuild of
    # every stored vector.
    PREFIX: Mapping[str, str] = {"document": "title: none | text: ", "query": "task: search result | query: "}

    def __init__(self, http: httpx2.Client, key: str) -> None:
        self._http = http
        self._headers = {"x-goog-api-key": key}

    def _call(self, model: str, method: str, body: dict[str, Any]) -> Any:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:{method}"
        return _post(self._http, self.name, url, self._headers, body)

    def complete(self, model: str, instructions: str, content: str, schema: dict[str, Any]) -> Reply:
        body = {
            "systemInstruction": {"parts": [{"text": instructions}]},
            "contents": [{"role": "user", "parts": [{"text": content}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseJsonSchema": simplify(schema),
                "maxOutputTokens": MAX_OUTPUT_TOKENS,
            },
        }
        reply = self._call(model, "generateContent", body)
        try:
            usage = reply.get("usageMetadata", {})
            tokens = int(usage.get("promptTokenCount", 0))
            # Thinking is counted apart from the answer and billed as output.
            output = int(usage.get("candidatesTokenCount", 0)) + int(usage.get("thoughtsTokenCount", 0))
            candidates = reply.get("candidates")
            if not candidates:  # the prompt itself was blocked
                return Reply(tokens, output, problem="blocked")
            reason = candidates[0].get("finishReason")
            if reason != "STOP":
                return Reply(tokens, output, problem="truncated" if reason == "MAX_TOKENS" else "blocked")
            parts = candidates[0]["content"]["parts"]
            text = "".join(part.get("text", "") for part in parts if not part.get("thought"))
        except _BROKEN:
            raise ProviderError("gemini: unexpected reply") from None
        return Reply(tokens, output, text)

    def embed(self, model: str, texts: Sequence[str], purpose: Literal["document", "query"], dimensions: int) -> Reply:
        """At most MAX_BATCH texts. This model normalises shortened vectors itself."""
        requests = [
            {
                "model": f"models/{model}",
                "content": {"parts": [{"text": self.PREFIX[purpose] + text}]},
                "embedContentConfig": {"outputDimensionality": dimensions},
            }
            for text in texts
        ]
        reply = self._call(model, "batchEmbedContents", {"requests": requests})
        try:
            tokens = int(reply.get("usageMetadata", {}).get("promptTokenCount", 0))
            vectors = [[float(number) for number in found["values"]] for found in reply["embeddings"]]
        except _BROKEN:
            raise ProviderError("gemini: unexpected reply") from None
        whole = len(vectors) == len(texts) and all(len(v) == dimensions and all(map(math.isfinite, v)) for v in vectors)
        return Reply(tokens, vectors=vectors, problem="" if whole else "wrong vectors")


class ChatCompletionsProvider:
    """Any server with OpenAI's chat completions format. Text only.

    It sends no output limit, because servers disagree on the field's name. Set one on the server.
    """

    name = "chat-completions"

    def __init__(self, http: httpx2.Client, base_url: str, key: str) -> None:
        self._http = http
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._headers = {"Authorization": f"Bearer {key}"}

    def complete(self, model: str, instructions: str, content: str, schema: dict[str, Any]) -> Reply:
        body = {
            "model": model,
            "messages": [{"role": "system", "content": instructions}, {"role": "user", "content": content}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "answer", "schema": simplify(schema)}},
        }
        reply = _post(self._http, self.name, self._url, self._headers, body)
        try:
            usage = reply.get("usage") or {}
            tokens, output = int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0))
            choice = reply["choices"][0]
            if choice.get("finish_reason") == "length":
                return Reply(tokens, output, problem="truncated")
            text = choice["message"].get("content")
        except _BROKEN:
            raise ProviderError("chat-completions: unexpected reply") from None
        if choice.get("finish_reason") != "stop" or not isinstance(text, str):
            return Reply(tokens, output, problem="blocked")
        return Reply(tokens, output, text)
