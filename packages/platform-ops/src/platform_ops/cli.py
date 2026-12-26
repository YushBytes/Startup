"""Operator commands. Anything that changes data asks who is acting and why, and is written to the audit log."""

import argparse
import json
import signal
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from common_utils.db import make_engine
from prometheus_client import REGISTRY, start_http_server
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from platform_ops import analytics, audit, datasets, governance, outbox, relevance, search
from platform_ops.app import build_consumers, start_observability
from platform_ops.ports import load_core
from platform_ops.settings import PlatformSettings, get_settings
from platform_ops.worker import QueueCollector, Worker


def _timestamp(value: str) -> datetime:
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise argparse.ArgumentTypeError("include a timezone, for example 2026-12-26T00:00:00Z")
    return moment


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="platform-ops", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    worker = commands.add_parser("worker", help="run event consumers until stopped")
    worker.add_argument("--only", nargs="+", metavar="CONSUMER", help="run just these consumers")

    dead = commands.add_parser("dead", help="list dead deliveries")
    dead.add_argument("--consumer")

    def changing(name: str, help_text: str) -> argparse.ArgumentParser:
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--operator", required=True, help="who is running this")
        command.add_argument("--reason", required=True)
        return command

    requeue = changing("requeue", "retry dead deliveries after fixing the cause")
    requeue.add_argument("--consumer", required=True)
    requeue.add_argument("--id", type=int, help="one delivery; default is all of them")

    replay = changing("replay", "deliver past events to a consumer again")
    replay.add_argument("--consumer", required=True)
    replay.add_argument("--since", type=_timestamp, required=True)
    replay.add_argument("--until", type=_timestamp, default=datetime.now(UTC))

    commands.add_parser("search-rebuild", help="recreate the search index from the catalogue")
    evaluate = commands.add_parser("search-eval", help="score every ranking against judged queries")
    evaluate.add_argument("dataset", type=Path)

    metrics = commands.add_parser("metrics-compute", help="recalculate daily metrics from raw events")
    metrics.add_argument("--since", type=date.fromisoformat, required=True)
    metrics.add_argument("--until", type=date.fromisoformat, default=datetime.now(UTC).date())
    commands.add_parser("quality", help="run the data quality checks; exits 1 on a violation")

    commands.add_parser("retention", help="delete data past its retention period now; the worker does this daily")

    dataset = changing("dataset-export", "write a consented dataset for ML; --reason is its purpose")
    dataset.add_argument("folder", type=Path)
    dataset.add_argument("--since", type=_timestamp, required=True)
    dataset.add_argument("--until", type=_timestamp, default=datetime.now(UTC))
    return parser


def _run_worker(settings: PlatformSettings, engine: Engine, only: list[str] | None) -> None:
    start_observability(settings, "platform-ops-worker")
    core = load_core(settings.core_adapter)
    consumers = build_consumers(settings, core)
    if unknown := set(only or ()) - set(consumers):
        sys.exit(f"unknown consumers: {', '.join(sorted(unknown))}. Known: {', '.join(consumers)}")
    chosen = [c for name, c in consumers.items() if not only or name in only]
    REGISTRY.register(QueueCollector(engine))
    start_http_server(settings.worker_metrics_port)
    # The core platform may bring tasks of its own, like consumers.
    tasks = analytics.tasks() + governance.tasks() + getattr(core, "tasks", list)()
    worker = Worker(engine, chosen, tasks, threads=settings.worker_threads)
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: worker.stop())
    worker.run()


def _run(args: argparse.Namespace, settings: PlatformSettings, engine: Engine) -> None:
    if args.command == "worker":
        _run_worker(settings, engine, args.only)
        return

    out = sys.stdout.write
    with Session(engine) as session, session.begin():
        match args.command:
            case "dead":
                query = select(outbox.EventDelivery).where(outbox.EventDelivery.status == "dead")
                if args.consumer:
                    query = query.where(outbox.EventDelivery.consumer == args.consumer)
                for d in session.scalars(query.order_by(outbox.EventDelivery.id).limit(200)):
                    out(f"{d.id}\t{d.consumer}\t{d.event_id}\t{d.attempts}\t{d.failure_reason}\n")
            case "requeue" | "replay":
                if not session.scalar(
                    text("SELECT count(*) FROM event_subscriptions WHERE consumer = :c"), {"c": args.consumer}
                ):
                    sys.exit(f"unknown consumer: {args.consumer}")
                if args.command == "requeue":
                    action, details = audit.Action.EVENTS_REQUEUED, {"delivery_id": args.id}
                    count = outbox.requeue_dead(session, args.consumer, args.id)
                else:
                    action, details = audit.Action.EVENTS_REPLAYED, {"since": args.since, "until": args.until}
                    count = outbox.replay(session, args.consumer, args.since, args.until)
                audit.record(
                    session,
                    action,
                    actor=f"cli:{args.operator}",
                    target_type="consumer",
                    target_id=args.consumer,
                    reason=args.reason,
                    details={**details, "deliveries": count},
                )
                out(f"{count} deliveries queued\n")
            case "search-rebuild":
                out(f"{search.rebuild(session, load_core(settings.core_adapter))} projects indexed\n")
            case "metrics-compute":
                days = [args.since + timedelta(n) for n in range((args.until - args.since).days + 1)]
                for day in days:
                    analytics.compute_day(session, day)
                out(f"{len(days)} days computed\n")
            case "quality":
                results = analytics.check_quality(session)
                for name, violations in results.items():
                    out(f"{name}\t{violations}\n")
                session.commit()
                if any(results.values()):
                    sys.exit(1)
            case "retention":
                for table, rows in governance.apply_retention(session).items():
                    out(f"{table}\t{rows}\n")
            case "dataset-export":
                manifest = datasets.export(
                    session,
                    args.folder,
                    since=args.since,
                    until=args.until,
                    purpose=args.reason,
                    operator=args.operator,
                )
                out(json.dumps(manifest, indent=2) + "\n")
            case "search-eval":
                judged = relevance.load_judgments(args.dataset)
                for name in search.RANKINGS:
                    out(relevance.evaluate(session, judged, name).model_dump_json() + "\n")


def main(argv: list[str] | None = None) -> None:
    args = _parser().parse_args(argv)
    settings = get_settings()
    engine = make_engine(settings.database_url.get_secret_value(), pool_size=settings.worker_threads + 3)
    try:
        _run(args, settings, engine)
    finally:
        engine.dispose()
