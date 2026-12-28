"""HTTP routes for this module. Person 1's API mounts them with `mount(app, context)`."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from typing import Annotated, Any
from uuid import UUID

from common_utils.web import ProblemError
from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from platform_ops import analytics, audit, governance, moderation, notifications, search
from platform_ops.ports import CorePlatform, Principal


@dataclass(frozen=True)
class Context:
    engine: Engine
    core: CorePlatform
    pseudonym: analytics.Pseudonymizer
    search_ranking: str = search.DEFAULT_RANKING

    @contextmanager
    def transaction(self) -> Iterator[Session]:
        # Opened inside handlers, not as a FastAPI dependency: those commit after the response is already sent.
        with Session(self.engine) as session, session.begin():
            yield session


def _context(request: Request) -> Context:
    context: Context = request.app.state.platform_ops
    return context


Ctx = Annotated[Context, Depends(_context)]


def _user(request: Request, ctx: Ctx) -> Principal:
    return ctx.core.authenticate(request)


User = Annotated[Principal, Depends(_user)]


def _optional_user(request: Request, ctx: Ctx) -> Principal | None:
    try:
        return ctx.core.authenticate(request)
    except ProblemError as error:
        if error.status == 401:
            return None
        raise


OptionalUser = Annotated[Principal | None, Depends(_optional_user)]


def _moderator(user: User) -> Principal:
    if not user.is_moderator:
        raise ProblemError(403, "forbidden", "This needs the moderator role.")
    return user


Moderator = Annotated[Principal, Depends(_moderator)]


def _administrator(user: User) -> Principal:
    if not user.is_administrator:
        raise ProblemError(403, "forbidden", "This needs the administrator role.")
    return user


Administrator = Annotated[Principal, Depends(_administrator)]

router = APIRouter(prefix="/api/v1")


@router.get("/search", tags=["search"])
def search_projects(ctx: Ctx, params: Annotated[search.SearchRequest, Query()]) -> search.SearchResponse:
    with ctx.transaction() as session:
        return search.search(session, params, ctx.search_ranking)


Page = Annotated[int, Query(ge=1, le=1000)]
PageSize = Annotated[int, Query(ge=1, le=100)]


@router.post("/reports", status_code=201, tags=["reports"])
def create_report(ctx: Ctx, user: User, body: moderation.ReportRequest) -> moderation.MyReport:
    with ctx.transaction() as session:
        return moderation.report(session, ctx.core, user, body)


@router.get("/reports/mine", tags=["reports"])
def list_my_reports(ctx: Ctx, user: User) -> list[moderation.MyReport]:
    with ctx.transaction() as session:
        return moderation.my_reports(session, user)


@router.post("/moderation/decisions/{decision_id}/appeal", status_code=201, tags=["reports"])
def create_appeal(ctx: Ctx, user: User, decision_id: UUID, body: moderation.AppealRequest) -> moderation.AppealView:
    with ctx.transaction() as session:
        return moderation.appeal(session, ctx.core, user, decision_id, body)


@router.get("/moderation/cases", tags=["moderation"])
def list_cases(
    ctx: Ctx, _: Moderator, status: moderation.CaseStatus = "open", page: Page = 1, page_size: PageSize = 50
) -> list[moderation.CaseSummary]:
    with ctx.transaction() as session:
        return moderation.queue(session, status, page, page_size)


@router.get("/moderation/cases/{case_id}", tags=["moderation"])
def get_case(ctx: Ctx, _: Moderator, case_id: UUID) -> moderation.CaseDetail:
    with ctx.transaction() as session:
        return moderation.detail(session, case_id)


@router.post("/moderation/cases/{case_id}/assign", tags=["moderation"])
def assign_case(ctx: Ctx, user: Moderator, case_id: UUID) -> moderation.CaseSummary:
    with ctx.transaction() as session:
        return moderation.assign(session, ctx.core, user, case_id)


@router.post("/moderation/cases/{case_id}/decision", status_code=201, tags=["moderation"])
def decide_case(ctx: Ctx, user: Moderator, case_id: UUID, body: moderation.DecisionRequest) -> moderation.CaseDetail:
    with ctx.transaction() as session:
        return moderation.decide(session, ctx.core, user, case_id, body)


@router.get("/moderation/appeals", tags=["moderation"])
def list_open_appeals(ctx: Ctx, _: Moderator) -> list[moderation.AppealView]:
    with ctx.transaction() as session:
        return moderation.open_appeals(session)


@router.post("/moderation/appeals/{decision_id}/decision", status_code=201, tags=["moderation"])
def decide_appeal(
    ctx: Ctx, user: Moderator, decision_id: UUID, body: moderation.AppealDecisionRequest
) -> moderation.AppealView:
    with ctx.transaction() as session:
        return moderation.decide_appeal(session, ctx.core, user, decision_id, body)


@router.get("/admin/audit", tags=["admin"])
def list_audit_entries(
    ctx: Ctx,
    _: Administrator,
    action: audit.Action | None = None,
    actor: str | None = None,
    target_id: str | None = None,
    before: Annotated[int | None, Query(description="Return entries older than this ID")] = None,
    limit: PageSize = 50,
) -> list[audit.AuditView]:
    with ctx.transaction() as session:
        return audit.find(session, action=action, actor=actor, target_id=target_id, before=before, limit=limit)


@router.get("/notifications", tags=["notifications"])
def list_notifications(
    ctx: Ctx, user: User, unread: bool = False, page: Page = 1, page_size: PageSize = 20
) -> notifications.Inbox:
    with ctx.transaction() as session:
        return notifications.inbox(session, user.user_id, unread_only=unread, page=page, page_size=page_size)


@router.post("/notifications/{notification_id}/read", status_code=204, tags=["notifications"])
def read_notification(ctx: Ctx, user: User, notification_id: UUID) -> None:
    with ctx.transaction() as session:
        notifications.mark_read(session, user.user_id, notification_id)


@router.get("/notifications/preferences", tags=["notifications"])
def get_email_preferences(ctx: Ctx, user: User) -> notifications.EmailPreferences:
    with ctx.transaction() as session:
        return notifications.get_preferences(session, user.user_id)


@router.put("/notifications/preferences", tags=["notifications"])
def set_email_preferences(ctx: Ctx, user: User, body: notifications.EmailPreferences) -> notifications.EmailPreferences:
    with ctx.transaction() as session:
        return notifications.set_preferences(session, user.user_id, body)


@router.post("/analytics/events", status_code=202, tags=["analytics"])
def collect_events(ctx: Ctx, user: OptionalUser, body: analytics.ClientBatch) -> analytics.IntakeResult:
    with ctx.transaction() as session:
        return analytics.collect(session, user, body)


@router.get("/analytics/projects/{project_id}", tags=["analytics"])
def get_project_stats(
    ctx: Ctx, user: User, project_id: UUID, days: Annotated[int, Query(ge=1, le=365)] = 28
) -> analytics.ProjectStats:
    with ctx.transaction() as session:
        return analytics.project_stats(session, ctx.core, user, project_id, days)


@router.get("/admin/metrics", tags=["admin"])
def list_metrics(
    ctx: Ctx,
    _: Administrator,
    since: date,
    until: date,
    metric: Annotated[list[str], Query()] = [],  # noqa: B006
) -> list[analytics.MetricPoint]:
    if until < since or (until - since).days > 366:
        raise ProblemError(422, "invalid_range", "Choose a range of at most 366 days.")
    with ctx.transaction() as session:
        return analytics.read_metrics(session, metric, since, until)


@router.get("/privacy/consent", tags=["privacy"])
def get_consent(ctx: Ctx, user: User) -> analytics.ConsentChoice:
    with ctx.transaction() as session:
        return analytics.get_consent(session, user.user_id)


@router.put("/privacy/consent", tags=["privacy"])
def set_consent(ctx: Ctx, user: User, body: analytics.ConsentChoice) -> analytics.ConsentChoice:
    with ctx.transaction() as session:
        return analytics.set_consent(session, ctx.pseudonym, user.user_id, body)


@router.get("/privacy/export", tags=["privacy"])
def export_my_data(ctx: Ctx, user: User) -> dict[str, Any]:
    with ctx.transaction() as session:
        return governance.export_person(session, ctx.pseudonym, user.user_id)


@router.get("/admin/legal-holds", tags=["admin"])
def list_legal_holds(ctx: Ctx, _: Administrator) -> list[governance.HoldView]:
    with ctx.transaction() as session:
        return governance.active_holds(session)


@router.post("/admin/legal-holds", status_code=201, tags=["admin"])
def place_legal_hold(ctx: Ctx, user: Administrator, body: governance.HoldRequest) -> governance.HoldView:
    with ctx.transaction() as session:
        return governance.place_hold(session, ctx.pseudonym, user.user_id, body)


@router.post("/admin/legal-holds/{hold_id}/release", tags=["admin"])
def release_legal_hold(ctx: Ctx, user: Administrator, hold_id: UUID) -> governance.HoldView:
    with ctx.transaction() as session:
        return governance.release_hold(session, ctx.pseudonym, user.user_id, hold_id)


def mount(app: FastAPI, context: Context) -> None:
    app.state.platform_ops = context
    app.include_router(router)

    @app.get("/readyz", include_in_schema=False)
    def readyz() -> JSONResponse:
        try:
            with context.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        except Exception:
            return JSONResponse({"status": "database unavailable"}, 503)
        return JSONResponse({"status": "ready"})
