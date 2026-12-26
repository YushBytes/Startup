"""Exports a governed dataset for machine learning: consenting people only, with a manifest and an expiry."""

import hashlib
import json
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from platform_ops import audit
from platform_ops.analytics import AnalyticsEvent, Consent, Pseudonymizer

FIELDS = ("name", "occurred_at", "project_id", "search_id", "outcome")
KEEP_FOR = timedelta(days=90)


def export(
    session: Session, folder: Path, *, since: datetime, until: datetime, purpose: str, operator: str
) -> dict[str, Any]:
    dataset_id = uuid4()
    # A new key per export: the file cannot be joined to production or to another export by person.
    alias = Pseudonymizer(secrets.token_bytes(32))
    window = (AnalyticsEvent.occurred_at >= since) & (AnalyticsEvent.occurred_at < until)
    rows = session.execute(
        select(AnalyticsEvent, Consent.user_id)
        .join(Consent, Consent.actor == AnalyticsEvent.actor)
        .where(window, Consent.analytics, Consent.ml_training)
        .order_by(AnalyticsEvent.occurred_at, AnalyticsEvent.event_id)
    )
    folder.mkdir(parents=True, exist_ok=True)
    data = folder / f"{dataset_id}.jsonl"
    digest, count = hashlib.sha256(), 0
    with data.open("wb") as file:
        for event, user_id in rows:
            record = {"person": alias(user_id), **{f: getattr(event, f) for f in FIELDS}}
            line = json.dumps(record, default=str).encode() + b"\n"
            file.write(line)
            digest.update(line)
            count += 1
    total = session.scalar(select(func.count()).select_from(AnalyticsEvent).where(window)) or 0
    now = datetime.now(UTC)
    manifest = {
        "dataset_id": str(dataset_id),
        "file": data.name,
        "sha256": digest.hexdigest(),
        "rows": count,
        "rows_excluded": total - count,
        "exclusion_rule": "events without a person who currently consents to both analytics and ML training",
        "fields": ["person", *FIELDS],
        "source": "analytics_events",
        "since": since.isoformat(),
        "until": until.isoformat(),
        "purpose": purpose,
        "basis": "user consent",
        "created_at": now.isoformat(),
        "created_by": operator,
        "delete_by": (now + KEEP_FOR).date().isoformat(),
    }
    (folder / f"{dataset_id}.manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    audit.record(
        session,
        audit.Action.DATASET_EXPORTED,
        actor=f"cli:{operator}",
        target_type="dataset",
        target_id=dataset_id,
        reason=purpose,
        details={k: manifest[k] for k in ("rows", "since", "until", "sha256", "delete_by")},
    )
    return manifest
