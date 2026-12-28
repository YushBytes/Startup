"""The gateway as the rest of this module sees it. Provider code stays behind it."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

from pydantic import BaseModel


@dataclass(frozen=True)
class Prompt[T: BaseModel]:
    """Change `version` with every change to the instructions or the output. It is stored with each result."""

    task: str
    version: str
    instructions: str
    output: type[T]


@dataclass(frozen=True)
class Completion[T: BaseModel]:
    value: T
    provider: str
    model: str


class AiUnavailableError(Exception):
    """No provider answered, or the budget is spent. Trying again later may help."""


class InvalidOutputError(Exception):
    """The model answered, but never in the agreed shape."""


class Gateway(Protocol):
    def complete[T: BaseModel](self, prompt: Prompt[T], data: Mapping[str, str]) -> Completion[T]:
        """`data` maps a label to untrusted text. It is redacted and fenced off from the instructions."""

    def embed(self, texts: Sequence[str], purpose: Literal["document", "query"]) -> list[list[float]]:
        """One vector of EMBEDDING_DIMENSIONS per text, in order."""
