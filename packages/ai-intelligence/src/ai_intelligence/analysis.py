"""Answers `analysis.requested`: reads the project, asks the model and sends suggestions to Person 1."""

import logging
from datetime import timedelta
from uuid import UUID, uuid5

from event_contracts import EventEnvelope, parse_payload
from event_contracts.payloads import AnalysisCompleted, AnalysisRequested, Outcome
from platform_ops import outbox
from platform_ops.worker import Consumer
from sqlalchemy.orm import Session

from ai_intelligence import copilot, profile
from ai_intelligence.core_client import (
    Analysis,
    Context,
    CoreClient,
    ExtractSource,
    GoneError,
    NotAllowedError,
    StaleError,
    UnavailableError,
)
from ai_intelligence.ports import Gateway, InvalidOutputError
from ai_intelligence.schemas import SCHEMA_VERSION, SafeExtract

log = logging.getLogger(__name__)
CONSUMER = "ai-analysis"


def _extract(context: Context, extracts: ExtractSource) -> SafeExtract | None:
    """The newest file that passed its scan. The text of any other file is never read."""
    file = next((f for f in context.files if f.scan.state == "passed"), None)
    extract = extracts.get(file.artifact_id) if file else None
    if file and extract and extract.sha256 != file.sha256:
        raise UnavailableError("the extract was made from other bytes than those that were scanned")
    return extract


def _analyse(gateway: Gateway, context: Context, extract: SafeExtract | None, run_id: UUID) -> Analysis:
    answers = {q.text: q.answer for q in context.questions if q.answer}
    text = {k: ", ".join(v) if isinstance(v, list) else v for k, v in context.content.items() if v}
    try:
        found, source = profile.build_profile(gateway, extract, text, answers)
        draft = copilot.draft(gateway, found, context.content, extract, answers)
    except InvalidOutputError:
        source = f"{copilot.VERSION} schema-{SCHEMA_VERSION}"
        return Analysis(run_id=run_id, revision=context.revision, source=source, outcome="failed")
    return Analysis(
        run_id=run_id,
        revision=context.revision,
        source=f"{source}; {draft.source}"[:200],
        proposals=draft.proposals,
        questions=draft.questions,
    )


def consumer(gateway: Gateway, core: CoreClient, extracts: ExtractSource) -> Consumer:
    def run(project_id: UUID, run_id: UUID) -> Outcome:
        context = core.context(project_id)
        return core.record(project_id, _analyse(gateway, context, _extract(context, extracts), run_id))

    def handle(session: Session, event: EventEnvelope) -> None:
        project_id = parse_payload(event, AnalysisRequested).project_id
        run_id = uuid5(event.event_id, "analysis")  # the same for every attempt, so a retry cannot store it twice
        try:
            try:
                outcome = run(project_id, run_id)
            except StaleError:  # someone edited the page meanwhile
                outcome = run(project_id, run_id)
        except (NotAllowedError, GoneError) as exc:
            log.info("analysis not done", extra={"project_id": project_id, "reason": type(exc).__name__})
            return
        completed = AnalysisCompleted(run_id=run_id, project_id=project_id, outcome=outcome)
        outbox.publish(session, "analysis.completed", completed)

    # Two model calls with their retries and a fallback can take 12 minutes. The attempts spread over about 9 hours, so
    # an outage or a spent budget delays a request instead of losing it.
    return Consumer(CONSUMER, frozenset({"analysis.requested"}), handle, timeout=timedelta(minutes=15), max_attempts=20)
