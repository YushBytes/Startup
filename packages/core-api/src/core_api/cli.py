"""Operator commands. The first administrator has to be appointed from outside the application."""

import argparse
import sys

from common_utils.db import make_engine
from common_utils.web import ProblemError
from sqlalchemy import select
from sqlalchemy.orm import Session

from core_api import accounts
from core_api.models import User
from core_api.settings import get_settings


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="core-api", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    role = commands.add_parser("set-role", help="appoint or remove a moderator or administrator")
    role.add_argument("email")
    role.add_argument("role", choices=["moderator", "administrator", "none"])
    role.add_argument("--operator", required=True, help="who is running this")
    role.add_argument("--reason", required=True)
    reset = commands.add_parser("reset-mfa", help="remove a lost second factor, and the staff role with it")
    reset.add_argument("email")
    reset.add_argument("--operator", required=True, help="who is running this")
    reset.add_argument("--reason", required=True)
    return parser


def main(argv: list[str] | None = None) -> None:
    args = _parser().parse_args(argv)
    settings = get_settings()
    engine = make_engine(settings.database_url.get_secret_value())
    with Session(engine) as session, session.begin():
        user_id = session.scalar(select(User.user_id).where(User.email == args.email.lower()))
        if user_id is None:
            sys.exit("no account has this email")
        actor = f"cli:{args.operator}"
        try:
            if args.command == "reset-mfa":
                accounts.reset_mfa(session, actor, user_id, accounts.MfaResetRequest(reason=args.reason))
            else:
                role = None if args.role == "none" else args.role
                accounts.set_role(session, actor, user_id, accounts.RoleRequest(role=role, reason=args.reason))
        except ProblemError as error:
            sys.exit(error.detail)
    engine.dispose()
