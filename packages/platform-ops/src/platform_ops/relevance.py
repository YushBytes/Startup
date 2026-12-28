"""Scores a ranking against judged queries, so ranking changes are decided by numbers."""

import json
import math
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy.orm import Session

from platform_ops.search import SearchRequest, search


class JudgedQuery(BaseModel):
    q: str
    # Project to grade: 3 exactly what was wanted, 2 good, 1 related. Anything else counts as 0.
    grades: dict[UUID, int]


class RelevanceScore(BaseModel):
    ranking: str
    queries: int
    ndcg_at_10: float
    mrr: float
    without_results: int


def load_judgments(path: Path) -> list[JudgedQuery]:
    return [JudgedQuery.model_validate(q) for q in json.loads(path.read_text(encoding="utf-8"))["queries"]]


def _dcg(grades: list[int]) -> float:
    return sum((2**g - 1) / math.log2(rank + 2) for rank, g in enumerate(grades))


def evaluate(session: Session, judged: list[JudgedQuery], ranking: str) -> RelevanceScore:
    ndcg = mrr = 0.0
    empty = 0
    for query in judged:
        hits = search(session, SearchRequest(q=query.q, page_size=10), ranking, record=False).items
        grades = [query.grades.get(h.project_id, 0) for h in hits]
        ndcg += _dcg(grades) / _dcg(sorted(query.grades.values(), reverse=True)[:10])
        mrr += next((1 / (i + 1) for i, g in enumerate(grades) if g), 0)
        empty += not hits
    n = len(judged)
    return RelevanceScore(
        ranking=ranking, queries=n, ndcg_at_10=round(ndcg / n, 4), mrr=round(mrr / n, 4), without_results=empty
    )
