"""Operator commands. The first administrator has to be appointed from outside the application."""

import argparse
import sys
from datetime import UTC, datetime
from typing import Any, get_args
from uuid import UUID

import httpx2
from common_utils.db import make_engine
from common_utils.web import ProblemError
from sqlalchemy import select
from sqlalchemy.orm import Session

from core_api import accounts
from core_api.models import Order, Refund, User
from core_api.payments import SIGNATURE_HEADER, LocalProvider, NoticeType, PaymentProvider, load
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
    pay = commands.add_parser("local-payment", help="pay an order with the test double, against a running local API")
    pay.add_argument("order_id", type=UUID)
    pay.add_argument("--type", default="payment.succeeded", choices=get_args(NoticeType))
    pay.add_argument("--api", default="http://127.0.0.1:8000")
    return parser


def _local_payment(session: Session, provider: PaymentProvider | None, args: argparse.Namespace) -> None:
    order = session.get(Order, args.order_id)
    if not isinstance(provider, LocalProvider) or order is None:
        sys.exit("this needs PAYMENT_PROVIDER=local and an existing order")
    amount = order.total_minor
    more: dict[str, Any] = {}
    if not args.type.startswith("payment."):
        refund = session.scalar(select(Refund).where(Refund.order_id == order.order_id, Refund.status == "approved"))
        more = {"payment_ref": order.payment_ref, "reference": f"local_{order.order_id.hex}"}
        if refund and args.type.startswith("refund."):
            amount, more["refund_id"], more["reference"] = refund.amount_minor, refund.refund_id, refund.refund_id.hex
    notice = provider.notice(args.type, order.order_id, amount, order.currency, datetime.now(UTC), **more)
    body = notice.model_dump_json().encode()
    reply = httpx2.post(
        f"{args.api}/api/v1/payments/local/webhook", content=body, headers={SIGNATURE_HEADER: provider.sign(body)}
    )
    if reply.status_code != 204:
        sys.exit(f"the API answered {reply.status_code}: {reply.text}")


def main(argv: list[str] | None = None) -> None:
    args = _parser().parse_args(argv)
    settings = get_settings()
    engine = make_engine(settings.database_url.get_secret_value())
    if args.command == "local-payment":
        with Session(engine) as session:
            _local_payment(session, load(settings), args)
        return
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
