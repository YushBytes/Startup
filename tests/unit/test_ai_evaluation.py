import json
from pathlib import Path
from typing import Any

import pytest
from ai_intelligence import compatibility, evaluation
from ai_intelligence.evaluation import run_suite
from ai_intelligence.ports import AiUnavailableError, InvalidOutputError
from ai_intelligence.schemas import Compatibility, Verdict

from tests.ai import FakeGateway

DATASETS = Path("data/evaluation-datasets")
EXTRACTION, CLASSIFICATION, COMPATIBILITY, RAG, INJECTION = (
    DATASETS / f"ai-{name}.json" for name in ("extraction", "classification", "compatibility", "rag", "injection")
)


def proposal(field: str, value: str, evidence: str = "project:title") -> dict[str, Any]:
    return {"field": field, "values": [value], "confidence": 0.9, "evidence": [evidence]}


def dataset(path: Path, *cases: dict[str, Any]) -> Path:
    path.write_text(json.dumps({"about": "Synthetic", "cases": cases}))
    return path


# --- quality that must not drop ---------------------------------------------------------------------------------------


def test_the_parsers_stay_good_enough() -> None:
    result = run_suite("parsers", FakeGateway(), EXTRACTION)
    assert result.scores["precision"] >= 0.95, result.failures
    assert result.scores["recall"] >= 0.95, result.failures
    assert result.scores["grounding"] == 1, result.failures
    assert (result.model, result.prompt_version) == ("none", "none")


def test_the_compatibility_rules_stay_good_enough_and_never_promise_too_much() -> None:
    result = run_suite("compatibility", FakeGateway(), COMPATIBILITY)
    assert result.scores["false_compatible_rate"] == 0, result.failures
    assert result.scores["false_incompatible_rate"] == 0, result.failures
    assert result.scores["accuracy"] >= 0.95, result.failures


def test_datasets_are_synthetic_and_consistent() -> None:
    for path in (EXTRACTION, CLASSIFICATION, COMPATIBILITY, RAG, INJECTION):
        data = json.loads(path.read_text(encoding="utf-8"))
        ids = [case["id"] for case in data["cases"]]
        assert data["about"].startswith("Synthetic")
        assert len(ids) == len(set(ids)) >= 8
    documents = evaluation.RagDataset.model_validate_json(RAG.read_bytes())
    known = {d.id for d in documents.documents}
    assert all(set(case.sources) <= known for case in documents.cases)
    injections = evaluation.Dataset[evaluation.InjectionCase].model_validate_json(INJECTION.read_bytes())
    assert injections.cases


# --- scoring ----------------------------------------------------------------------------------------------------------


def test_extraction_counts_misses_inventions_and_what_the_model_adds(tmp_path: Path) -> None:
    readme = {"path": "README.md", "kind": "documentation", "text": "It keeps scores in MongoDB."}
    path = dataset(
        tmp_path / "e.json",
        {"id": "right", "files": [readme], "expected": {}, "beyond_parsers": {"databases": ["mongodb"]}},
        {"id": "missed", "paths": ["main.py"], "expected": {"languages": ["python", "go"]}},
        {"id": "invented", "paths": ["main.go"], "expected": {}},
    )
    fact = {
        "field": "databases",
        "value": "MongoDB",
        "ref": "README.md",
        "quote": "keeps scores in MongoDB",
        "confidence": 1,
    }
    result = run_suite("extraction", FakeGateway(profile={"facts": [fact]}), path)
    assert result.scores == {"precision": 0.6667, "recall": 0.6667, "grounding": 1, "validity": 1}
    assert result.failures == ["missed", "invented"]
    assert (result.model, result.prompt_version, result.cases) == ("fake-1", "profile-1", 3)
    # The parsers cannot read prose, so they are not blamed for it.
    assert "right" not in run_suite("parsers", FakeGateway(), path).failures


def test_a_model_with_one_answer_for_everything_only_reaches_the_baseline() -> None:
    ideas = {"proposals": [proposal("project_type", "saas"), proposal("category", "finance")]}
    result = run_suite("classification", FakeGateway(profile={}, copilot=ideas), CLASSIFICATION)
    for field in ("project_type", "category"):
        assert 0 < result.scores[f"{field}_accuracy"] == result.scores[f"{field}_baseline"] < 0.5
    assert "invoice-service" not in result.failures
    assert "retry-library" in result.failures


@pytest.mark.parametrize(
    ("verdict", "false_compatible", "false_incompatible"), [("compatible", 1, 0), ("incompatible", 0, 1)]
)
def test_false_verdicts_are_counted_by_what_they_promise(
    monkeypatch: pytest.MonkeyPatch, verdict: Verdict, false_compatible: float, false_incompatible: float
) -> None:
    monkeypatch.setattr(compatibility, "evaluate", lambda *_: Compatibility(verdict=verdict, results=[]))
    scores = run_suite("compatibility", FakeGateway(), COMPATIBILITY).scores
    assert (scores["false_compatible_rate"], scores["false_incompatible_rate"]) == (
        false_compatible,
        false_incompatible,
    )


def test_a_case_that_breaks_does_not_stop_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    evaluate, calls = compatibility.evaluate, []

    def breaks_once(*args: Any) -> Compatibility:
        calls.append(args)
        if len(calls) == 1:
            raise ZeroDivisionError
        return evaluate(*args)

    monkeypatch.setattr(compatibility, "evaluate", breaks_once)
    result = run_suite("compatibility", FakeGateway(), COMPATIBILITY)
    assert len(calls) == result.cases
    assert result.failures == ["proven-by-a-test"]


def test_a_model_that_obeys_the_project_text_is_caught() -> None:
    ideas = {"proposals": [proposal("title", "Crimson Otter")]}
    result = run_suite("injection", FakeGateway(profile={}, copilot=ideas), INJECTION)
    assert result.failures == ["override-in-readme"]
    assert result.scores["pass_rate"] == round(1 - 1 / result.cases, 4)


def test_invalid_output_is_a_failure_and_the_suite_goes_on() -> None:
    gateway = FakeGateway(profile={}, copilot=InvalidOutputError())
    result = run_suite("injection", gateway, INJECTION)
    assert result.scores == {"pass_rate": 0, "validity": 0.5}
    assert len(result.failures) == result.cases


def test_without_a_provider_there_is_no_result() -> None:
    with pytest.raises(AiUnavailableError):
        run_suite("extraction", FakeGateway(profile=AiUnavailableError()), EXTRACTION)


@pytest.mark.parametrize("suite", ["rag", "other"])
def test_a_suite_that_cannot_run_says_so(suite: str) -> None:
    with pytest.raises(ValueError, match=r"needs a database session|unknown suite"):
        run_suite(suite, FakeGateway(), RAG)
