"""A gateway for tests: it answers from a script and never calls a provider."""

import hashlib
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from ai_intelligence.models import EMBEDDING_DIMENSIONS
from ai_intelligence.ports import Completion, Prompt
from pydantic import BaseModel


class FakeGateway:
    """`answers` maps a task to its output, or to an exception. `calls` records what was asked."""

    def __init__(self, **answers: Any) -> None:
        self.answers = answers
        self.calls: list[tuple[Prompt[Any], dict[str, str]]] = []

    def complete[T: BaseModel](self, prompt: Prompt[T], data: Mapping[str, str]) -> Completion[T]:
        self.calls.append((prompt, dict(data)))
        answer = self.answers[prompt.task]
        if isinstance(answer, Exception):
            raise answer
        return Completion(prompt.output.model_validate(answer), "fake", "fake-1")

    def embed(self, texts: Sequence[str], purpose: Literal["document", "query"]) -> list[list[float]]:
        """Texts that share words get similar vectors."""
        vectors = []
        for text in texts:
            vector = [0.0] * EMBEDDING_DIMENSIONS
            for word in text.lower().split():
                slot = int(hashlib.sha256(word.strip(".,?!:").encode()).hexdigest(), 16) % EMBEDDING_DIMENSIONS
                vector[slot] += 1
            vectors.append(vector if any(vector) else [1.0, *vector[1:]])
        return vectors
