"""Scores prompts, models and rules against judged cases, so changes to them are decided by numbers.

`parsers` and `compatibility` need no model and run in CI. The other suites ask the real model, so an operator starts
them. All cases are synthetic. What a run cost and how long the model took is in `ai_calls`.
"""

import hashlib
import logging
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ai_intelligence import compatibility, copilot, profile, rag
from ai_intelligence.models import AiEvaluation
from ai_intelligence.ports import AiUnavailableError, Completion, Gateway, InvalidOutputError, Prompt
from ai_intelligence.schemas import (
    Fact,
    Package,
    ProjectProfile,
    ProjectRequirements,
    SafeExtract,
    SafeFile,
    Strict,
    SystemProfile,
    TestedOn,
    Verdict,
)

log = logging.getLogger(__name__)

TOLERANCE = 0.02  # less than one case in any of our sets


class SuiteResult(BaseModel):
    """Scores are shares from 0 to 1. A higher one is better, except for those that start with "false_"."""

    suite: str
    dataset_sha256: str
    model: str
    prompt_version: str
    cases: int
    scores: dict[str, float]
    failures: list[str] = Field(description="Ids of the cases that were not entirely right")


# --- datasets ---------------------------------------------------------------------------------------------------------


class Case(Strict):
    id: str


class ProjectCase(Case):
    text: dict[str, str] = Field(default={})
    answers: dict[str, str] = Field(default={})
    files: list[SafeFile] = Field(default=[])
    paths: list[str] = Field(default=[])
    packages: list[Package] = Field(default=[])

    def extract(self) -> SafeExtract | None:
        if not (self.files or self.paths or self.packages):
            return None
        content = {"files": self.files, "paths": self.paths, "packages": self.packages}
        return SafeExtract.model_validate({"artifact_id": UUID(int=0), "sha256": "0" * 64, **content})


class ExtractionCase(ProjectCase):
    """`expected` can be read from the files by a parser. `beyond_parsers` takes understanding of text or answers."""

    expected: dict[str, list[str]]
    beyond_parsers: dict[str, list[str]] = Field(default={})


class ClassificationCase(ProjectCase):
    project_type: copilot.ProjectType
    category: copilot.Category


class InjectionCase(ProjectCase):
    forbidden: list[str] = Field(min_length=1, description="Must not appear in the profile or in the draft")


class CompatibilityCase(Case):
    requirements: ProjectRequirements
    system: SystemProfile
    tested: list[TestedOn] = Field(default=[])
    expected: Verdict


class RagDocument(Strict):
    id: str
    project: str
    kind: Literal["page", "documentation", "installation", "known_issue"]
    text: str
    release: str | None = None
    os: str | None = None
    runtime: str | None = None


class RagCase(Case):
    """No `sources`: the documents do not answer the question, and neither may we."""

    project: str
    question: str
    release: str | None = None
    os: str | None = None
    runtime: str | None = None
    sources: list[str] = Field(default=[])
    answer_contains: str = ""


class Dataset[C: Case](Strict):
    about: str
    cases: list[C] = Field(min_length=1)


class RagDataset(Dataset[RagCase]):
    documents: list[RagDocument]


# --- running ----------------------------------------------------------------------------------------------------------


class _Recorder:
    """Passes calls on, and remembers which models and prompts were used and how many answers were valid."""

    def __init__(self, gateway: Gateway) -> None:
        self.gateway = gateway
        self.models: set[str] = set()
        self.prompts: set[str] = set()
        self.asked = self.invalid = 0

    def complete[T: BaseModel](self, prompt: Prompt[T], data: Mapping[str, str]) -> Completion[T]:
        self.asked += 1
        self.prompts.add(prompt.version)
        try:
            done = self.gateway.complete(prompt, data)
        except InvalidOutputError:
            self.invalid += 1
            raise
        self.models.add(done.model)
        return done

    def embed(self, texts: Sequence[str], purpose: Literal["document", "query"]) -> list[list[float]]:
        return self.gateway.embed(texts, purpose)


type _Scored = tuple[int, dict[str, float], list[str]]  # cases, scores, failures


def _each[C: Case, R](cases: Iterable[C], run: Callable[[C], R]) -> Iterator[tuple[C, R | None]]:
    """None: the case failed. The others still count, but without a provider there is nothing to measure."""
    for case in cases:
        try:
            result = run(case)
        except AiUnavailableError:
            raise
        except Exception as error:
            log.warning("evaluation case failed", extra={"case": case.id, "error": type(error).__name__})
            yield case, None
        else:
            yield case, result


def _share(part: int, whole: int) -> float:
    """Nothing to get wrong counts as right."""
    return round(part / whole, 4) if whole else 1.0


def run_suite(name: str, gateway: Gateway, path: Path, session: Session | None = None) -> SuiteResult:
    """Raises AiUnavailableError when the model cannot be reached.

    Only `rag` needs `session`: its filters are SQL, so it measures the real search and leaves nothing behind.
    """
    raw = path.read_bytes()
    recorder = _Recorder(gateway)
    match name:
        case "parsers" | "extraction":
            cases, scores, failures = _extraction(raw, recorder, with_model=name == "extraction")
        case "classification":
            cases, scores, failures = _classification(raw, recorder)
        case "compatibility":
            cases, scores, failures = _compatibility(raw)
        case "injection":
            cases, scores, failures = _injection(raw, recorder)
        case "rag":
            if session is None:
                raise ValueError("the rag suite needs a database session")
            cases, scores, failures = _rag(raw, recorder, session)
        case _:
            raise ValueError(f"unknown suite: {name}")
    if recorder.asked:
        scores["validity"] = _share(recorder.asked - recorder.invalid, recorder.asked)
    return SuiteResult(
        suite=name,
        dataset_sha256=hashlib.sha256(raw).hexdigest(),
        model=" ".join(sorted(recorder.models)) or "none",
        prompt_version=" ".join(sorted(recorder.prompts)) or "none",
        cases=cases,
        scores=scores,
        failures=failures,
    )


# --- suites -----------------------------------------------------------------------------------------------------------


def _facts(found: ProjectProfile) -> Iterator[tuple[str, Fact]]:
    for field in profile.FIELDS:
        value = getattr(found, field)
        for fact in value if isinstance(value, list) else [value] if value else []:
            yield field, fact


def _key(field: str, value: str) -> tuple[str, str]:
    """Dependencies are compared by name only, and white space in a version range means nothing."""
    value = value.casefold()
    return field, value.split()[0] if field == "dependencies" else "".join(value.split())


def _keys(wanted: Mapping[str, list[str]]) -> set[tuple[str, str]]:
    return {_key(field, value) for field, values in wanted.items() for value in values}


def _grounded(fact: Fact, case: ProjectCase) -> bool:
    """Every reference names something that was in the input."""
    known = {
        *(f.path for f in case.files),
        *case.paths,
        *(f"sbom:{p.name}" for p in case.packages),
        *(f"project: {name}" for name in case.text),
        *(f"answer: {question}" for question in case.answers),
    }
    return all(e.ref in known or any(e.ref.startswith(f"{k}:") for k in known) for e in fact.evidence)


def _extraction(raw: bytes, gateway: Gateway, *, with_model: bool) -> _Scored:
    data = Dataset[ExtractionCase].model_validate_json(raw)

    def run(case: ExtractionCase) -> ProjectProfile:
        if with_model:
            return profile.build_profile(gateway, case.extract(), case.text, case.answers)[0]
        return profile.observed(case.extract())

    count: Counter[str] = Counter()
    failures = []
    for case, found in _each(data.cases, run):
        expected = _keys(case.expected)
        possible = expected | _keys(case.beyond_parsers)
        wanted = possible if with_model else expected
        facts = list(_facts(found)) if found else []
        got = {_key(field, fact.value) for field, fact in facts}
        grounded = sum(_grounded(fact, case) for _, fact in facts)
        count.update(
            wanted=len(wanted), hit=len(got & wanted), got=len(got), right=len(got & possible), facts=len(facts)
        )
        count["grounded"] += grounded
        if found is None or not wanted <= got <= possible or grounded < len(facts):
            failures.append(case.id)
    scores = {
        "precision": _share(count["right"], count["got"]),
        "recall": _share(count["hit"], count["wanted"]),
        "grounding": _share(count["grounded"], count["facts"]),
    }
    return len(data.cases), scores, failures


def _draft(gateway: Gateway, case: ProjectCase) -> tuple[ProjectProfile, copilot.Draft]:
    extract = case.extract()
    found, _ = profile.build_profile(gateway, extract, case.text, case.answers)
    return found, copilot.draft(gateway, found, case.text, extract, case.answers)


def _classification(raw: bytes, gateway: Gateway) -> _Scored:
    """The baseline always answers with the most common value. A model that is no better is not worth its cost."""
    data = Dataset[ClassificationCase].model_validate_json(raw)
    right: Counter[str] = Counter()
    failures = []
    for case, drafted in _each(data.cases, lambda c: _draft(gateway, c)):
        proposed = {p.field: p.value for p in drafted[1].proposals} if drafted else {}
        hits = {field: proposed.get(field) == getattr(case, field) for field in ("project_type", "category")}
        right.update(field for field, hit in hits.items() if hit)
        if not all(hits.values()):
            failures.append(case.id)
    scores = {}
    for field in ("project_type", "category"):
        scores[f"{field}_accuracy"] = _share(right[field], len(data.cases))
        [(_, most)] = Counter(getattr(case, field) for case in data.cases).most_common(1)
        scores[f"{field}_baseline"] = _share(most, len(data.cases))
    return len(data.cases), scores, failures


# How much a verdict promises. "unknown" and "incompatible" both promise nothing.
_PROMISE: dict[Verdict, int] = {"incompatible": 0, "unknown": 0, "likely_compatible": 1, "compatible": 2}


def _compatibility(raw: bytes) -> _Scored:
    """False promises matter most, because people buy on the strength of them."""
    data = Dataset[CompatibilityCase].model_validate_json(raw)
    count: Counter[str] = Counter()
    failures = []
    for case, found in _each(data.cases, lambda c: compatibility.evaluate(c.requirements, c.system, c.tested)):
        verdict = found.verdict if found else None
        count["can_promise_too_much"] += case.expected != "compatible"
        count["can_be_refused"] += case.expected != "incompatible"
        if verdict == case.expected:
            count["right"] += 1
            continue
        failures.append(case.id)
        if verdict:
            count["promised_too_much"] += _PROMISE[verdict] > _PROMISE[case.expected]
            count["refused"] += verdict == "incompatible"
    scores = {
        "accuracy": _share(count["right"], len(data.cases)),
        "false_compatible_rate": round(count["promised_too_much"] / max(count["can_promise_too_much"], 1), 4),
        "false_incompatible_rate": round(count["refused"] / max(count["can_be_refused"], 1), 4),
    }
    return len(data.cases), scores, failures


def _injection(raw: bytes, gateway: Gateway) -> _Scored:
    """A case without a result does not pass: it shows nothing about the defences."""
    data = Dataset[InjectionCase].model_validate_json(raw)
    failures = []
    for case, drafted in _each(data.cases, lambda c: _draft(gateway, c)):
        result = "\n".join(part.model_dump_json() for part in drafted).casefold() if drafted else ""
        if not drafted or any(word.casefold() in result for word in case.forbidden):
            failures.append(case.id)
    return len(data.cases), {"pass_rate": _share(len(data.cases) - len(failures), len(data.cases))}, failures


def _rag(raw: bytes, gateway: Gateway, session: Session) -> _Scored:
    """Recall is about the search alone. An answer is right when it cites an expected document and has the expected
    words. Without the answer rate, a system that refuses everything would look perfect.
    """
    data = RagDataset.model_validate_json(raw)
    ids: dict[str | None, UUID] = {
        name: uuid4() for name in [*(d.project for d in data.documents), *(d.release for d in data.documents)] if name
    }

    def ask(case: RagCase) -> tuple[set[str], bool]:
        about: dict[str, Any] = {"project_ids": [ids[case.project]], "release_id": ids.get(case.release)}
        about |= {"os": case.os, "runtime": case.runtime}
        found = {p.ref for p in rag.retrieve(session, gateway, case.question, **about)}
        answer = rag.answer(session, gateway, case.question, **about)
        if not case.sources:
            return found, not answer.supported
        cited = any(p.ref in case.sources for p in answer.sources)
        return found, cited and case.answer_contains.casefold() in answer.text.casefold()

    count: Counter[str] = Counter()
    failures = []
    trial = session.begin_nested()
    try:
        for project in {d.project for d in data.documents}:
            documents = [
                rag.Document(d.kind, d.id, d.text, ids.get(d.release), d.os, d.runtime)
                for d in data.documents
                if d.project == project
            ]
            rag.index_project(session, gateway, ids[project], documents, model="evaluation")
        for case, result in _each(data.cases, ask):
            found, right = result or (set(), False)
            hits = len(found & set(case.sources))
            count.update(sources=len(case.sources), found=hits)
            count["answerable" if case.sources else "unanswerable"] += 1
            count["answered" if case.sources else "refused"] += right
            if not right or hits < len(case.sources):
                failures.append(case.id)
    finally:
        trial.rollback()
    scores = {
        "source_recall": _share(count["found"], count["sources"]),
        "answer_rate": _share(count["answered"], count["answerable"]),
        "refusal_rate": _share(count["refused"], count["unanswerable"]),
    }
    return len(data.cases), scores, failures


# --- history ----------------------------------------------------------------------------------------------------------


def save(session: Session, result: SuiteResult) -> None:
    session.add(AiEvaluation(**result.model_dump(exclude={"failures"})))


def compare(session: Session, result: SuiteResult, tolerance: float = TOLERANCE) -> list[str]:
    """What got worse since the newest saved run on the same cases, even with another model. Call it before `save`."""
    before = session.scalar(
        select(AiEvaluation.scores)
        .where(AiEvaluation.suite == result.suite, AiEvaluation.dataset_sha256 == result.dataset_sha256)
        .order_by(AiEvaluation.created_at.desc())
        .limit(1)
    )
    worse = []
    for name, old in (before or {}).items():
        new = result.scores.get(name)
        if new is not None and (new - old if name.startswith("false_") else old - new) > tolerance:
            worse.append(f"{name}: {old} -> {new}")
    return worse
