"""Operator commands. The service itself runs with `uvicorn ai_intelligence.app:create_app --factory`."""

import argparse
import sys
from pathlib import Path

from common_utils.db import make_engine
from platform_ops.ports import load_core
from platform_ops.settings import PlatformSettings
from sqlalchemy.orm import Session

from ai_intelligence import evaluation, rag
from ai_intelligence.gateway import build_gateway
from ai_intelligence.settings import get_settings


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ai-intelligence", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("rag-rebuild", help="make the documentation index again; needed after a change of model")
    evaluate = commands.add_parser("evaluate", help="score a suite with the real model; exits 1 when it got worse")
    evaluate.add_argument("suite")
    evaluate.add_argument("dataset", type=Path)
    return parser


def main(argv: list[str] | None = None) -> None:
    args = _parser().parse_args(argv)
    settings = get_settings()
    engine = make_engine(settings.database_url.get_secret_value())
    gateway = build_gateway(settings, engine)
    try:
        with Session(engine) as session, session.begin():
            if args.command == "rag-rebuild":
                core = load_core(PlatformSettings().core_adapter)  # type: ignore[call-arg]
                count = rag.rebuild(session, core, gateway, settings.embedding_model)
                sys.stdout.write(f"{count} projects indexed\n")
                return
            result = evaluation.run_suite(args.suite, gateway, args.dataset, session)
            worse = evaluation.compare(session, result)
            evaluation.save(session, result)
            sys.stdout.write(result.model_dump_json(indent=2) + "\n")
        if worse:
            sys.exit(f"worse than the last run: {worse}")
    finally:
        engine.dispose()
