"""Operator commands, and the worker. The service itself runs with `uvicorn artifact_processing.app:create_app`."""

import argparse
import signal
import sys
import threading
from uuid import UUID

from common_utils.db import make_engine
from common_utils.logs import setup_logging
from common_utils.tracing import setup_tracing
from platform_ops.worker import Worker
from prometheus_client import REGISTRY, start_http_server
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from artifact_processing.app import SignatureCollector, build_pipeline, clean_up, open_storage
from artifact_processing.models import Artifact
from artifact_processing.pipeline import request_scan
from artifact_processing.settings import ArtifactSettings, get_settings
from artifact_processing.storage import Storage


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="artifact-processing", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("worker", help="scan uploaded files until stopped")
    rescan = commands.add_parser("rescan", help="scan again, for example with new signatures; the worker does the work")
    chosen = rescan.add_mutually_exclusive_group(required=True)
    chosen.add_argument("--artifact", type=UUID)
    chosen.add_argument("--all", action="store_true")
    orphans = commands.add_parser("orphans", help="list files that were stored more than a day ago and have no row")
    orphans.add_argument("--delete", action="store_true", help="never after a restore of the database")
    return parser


def _orphans(engine: Engine, storage: Storage, *, delete: bool) -> None:
    """A crash between storing a file and its row leaves one. Nothing deletes them by itself: with an old copy of the
    database, files that customers bought would look the same."""
    count = 0
    with Session(engine) as session:
        for key in storage.stored():
            row = session.get(Artifact, key.artifact_id)
            if row is None or row.sha256 != key.sha256:
                count += 1
                sys.stdout.write(f"{key}\n")
                if delete:
                    storage.remove(key)
    sys.stdout.write(f"{count} files without a row{', deleted' if delete else ''}\n")


def _run_worker(settings: ArtifactSettings) -> None:
    setup_logging("artifact-worker", settings.log_level)
    setup_tracing("artifact-worker", settings.app_env, settings.otlp_endpoint)
    engine = make_engine(settings.database_url.get_secret_value())
    pipeline = build_pipeline(settings, engine)
    if pipeline.malware:
        REGISTRY.register(SignatureCollector(pipeline.malware))
    start_http_server(settings.artifact_metrics_port)
    worker = Worker(engine, [pipeline.consumer()], [clean_up(pipeline.storage)], threads=1)
    threads = [threading.Thread(target=pipeline.run), threading.Thread(target=pipeline.run_builds)]

    def stop(*_: object) -> None:
        worker.stop()
        pipeline.stop()

    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, stop)
    for thread in threads:
        thread.start()
    try:
        worker.run()
    finally:  # also when it could not start, or the process would stay without doing anything
        stop()
        for thread in threads:
            thread.join()
        engine.dispose()


def main(argv: list[str] | None = None) -> None:
    args = _parser().parse_args(argv)
    settings = get_settings()
    if args.command == "worker":
        _run_worker(settings)
        return
    engine = make_engine(settings.database_url.get_secret_value())
    try:
        if args.command == "orphans":
            _orphans(engine, open_storage(settings), delete=args.delete)
            return
        with Session(engine) as session, session.begin():
            count = request_scan(session, None if args.all else args.artifact)
    finally:
        engine.dispose()
    if args.artifact and not count:
        sys.exit("There is no such file, or it is being scanned now.")
    sys.stdout.write(f"{count} files wait for a scan\n")
