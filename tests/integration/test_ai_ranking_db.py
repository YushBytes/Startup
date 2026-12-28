import json
from collections.abc import Sequence
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from ai_intelligence.evaluation import SuiteResult, compare, run_suite, save
from ai_intelligence.models import EMBEDDING_DIMENSIONS, AiEvaluation, RagChunk
from ai_intelligence.ranking import similar_projects
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from tests.ai import FakeGateway

RAG = Path("data/evaluation-datasets/ai-rag.json")


def add(session: Session, project_id: UUID, *directions: tuple[float, float], kind: str = "page") -> None:
    for position, direction in enumerate(directions):
        session.add(
            RagChunk(
                project_id=project_id,
                kind=kind,
                ref="page",
                position=position,
                text="text",
                embedding_model="fake",
                embedding=[*direction, *[0.0] * (EMBEDDING_DIMENSIONS - 2)],
            )
        )


def test_similar_projects_compares_the_average_of_the_public_pages(db: Engine) -> None:
    one, near, middle, far, documents_only, unknown = (uuid4() for _ in range(6))
    with Session(db) as session, session.begin():
        add(session, one, (1, 0))
        add(session, near, (1, 0.1))
        add(session, middle, (1, 0), (0, 1))  # one chunk is identical, the average is not
        add(session, far, (0, 1))
        add(session, documents_only, (1, 0), kind="documentation")
        session.flush()
        assert similar_projects(session, one, 10) == [near, middle, far]
        assert similar_projects(session, one, 1) == [near]
        assert similar_projects(session, documents_only, 10) == []
        assert similar_projects(session, unknown, 10) == []


def result(suite: str = "rag", sha: str = "a", **scores: float) -> SuiteResult:
    return SuiteResult(
        suite=suite, dataset_sha256=sha, model="m", prompt_version="p", cases=10, scores=scores, failures=["x"]
    )


def test_a_run_is_compared_with_the_newest_one_on_the_same_cases(db: Engine) -> None:
    def store(saved: SuiteResult) -> None:
        with Session(db) as session, session.begin():
            save(session, saved)

    with Session(db) as session:
        assert compare(session, result(recall=0.1)) == []
    store(result(recall=1, false_rate=0))
    store(result(recall=0.8, false_rate=0.1))
    store(result(sha="b", recall=1))
    store(result(suite="other", recall=1))
    with Session(db) as session:
        assert compare(session, result(recall=0.79, false_rate=0.11)) == []
        assert compare(session, result(recall=0.7, false_rate=0)) == ["recall: 0.8 -> 0.7"]
        assert compare(session, result(recall=0.9, false_rate=0.2)) == ["false_rate: 0.1 -> 0.2"]
        assert session.scalar(select(func.count()).select_from(AiEvaluation)) == 4


def test_the_rag_suite_scores_search_answers_and_refusals_and_leaves_nothing_behind(db: Engine, tmp_path: Path) -> None:
    documents = [
        {"id": "port", "project": "a", "kind": "documentation", "text": "the default port is 8086"},
        {"id": "backup", "project": "a", "kind": "documentation", "text": "run backup to save every list"},
        {"id": "other", "project": "b", "kind": "documentation", "text": "webhooks are sent again after an hour"},
    ]
    cases = [
        {"id": "right", "question": "what is the default port", "sources": ["port"], "answer_contains": "8086"},
        {"id": "wrong-words", "question": "run backup to save", "sources": ["backup"], "answer_contains": "list"},
        {"id": "not-found", "question": "zebra", "sources": ["backup"]},
        {"id": "refused", "question": "webhooks are sent again after"},
        {"id": "made-up", "question": "is the default port open"},
    ]
    path = tmp_path / "rag.json"
    path.write_text(
        json.dumps({"about": "Synthetic", "documents": documents, "cases": [c | {"project": "a"} for c in cases]})
    )
    gateway = FakeGateway(answer={"text": "The port is 8086.", "passages": [1]})
    with Session(db) as session, session.begin():
        scored = run_suite("rag", gateway, path, session)
        save(session, scored)
    assert scored.scores == {"source_recall": 0.6667, "answer_rate": 0.3333, "refusal_rate": 0.5, "validity": 1}
    assert scored.failures == ["wrong-words", "not-found", "made-up"]
    with Session(db) as session:
        assert session.scalar(select(func.count()).select_from(RagChunk)) == 0
        assert session.scalar(select(AiEvaluation.scores)) == scored.scores


class Counting(FakeGateway):
    embedded = 0

    def embed(self, texts: Sequence[str], purpose: Literal["document", "query"]) -> list[list[float]]:
        self.embedded += purpose == "document"
        return super().embed(texts, purpose)


def test_the_real_rag_cases_can_run(db: Engine) -> None:
    """Word overlap finds no synonyms, so this checks the filters and not the quality of a real embedding model."""
    gateway = Counting(answer={})
    with Session(db) as session:
        scored = run_suite("rag", gateway, RAG, session)
    assert gateway.embedded == 2  # one request for each project
    assert scored.scores["refusal_rate"] == 1
    assert scored.scores["answer_rate"] == 0
    seen = [text for _, data in gateway.calls for text in data.values() if "export format is" in text]
    assert any("JSON" in text for text in seen)
    asked_1, asked_2 = (
        [" ".join(d.values()) for _, d in gateway.calls if d["question"] == "Which export format is used?"][i]
        for i in (0, 1)
    )
    assert "is CSV" in asked_1
    assert "is JSON" not in asked_1
    assert "is JSON" in asked_2
