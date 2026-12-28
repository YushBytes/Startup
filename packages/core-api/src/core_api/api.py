"""HTTP routes for accounts and access.

Calls to GitHub happen between transactions, never inside one: they can be slow, and a
rollback cannot undo them.
"""

import hmac
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Annotated, Any, Literal
from uuid import UUID

import httpx2
from common_utils.web import ProblemError
from fastapi import APIRouter, BackgroundTasks, Depends, Header, Query, Request, Response
from platform_ops.api import Administrator, Ctx, Moderator, Page, PageSize, User
from platform_ops.notifications import EmailSender
from pydantic import SecretStr

from core_api import (
    accounts,
    breaches,
    catalogue,
    enforcement,
    entitlements,
    evidence,
    licences,
    limits,
    mail,
    mfa,
    offers,
    orders,
    projects,
    publishing,
    refunds,
    releases,
    security,
)
from core_api.payments import PaymentProvider
from core_api.platform_adapter import bearer
from core_api.settings import CoreSettings


@dataclass(frozen=True)
class Core:
    settings: CoreSettings
    mail: EmailSender
    http: httpx2.Client
    payments: PaymentProvider | None = None


def _core(request: Request) -> Core:
    core: Core = request.app.state.core
    return core


Services = Annotated[Core, Depends(_core)]


def _check_key(sent: str, expected: SecretStr) -> None:
    if not hmac.compare_digest(sent.encode(), expected.get_secret_value().encode()):
        raise ProblemError(401, "invalid_service_key", "The service key is not valid.")


def _artifacts_service(core: Services, x_service_key: Annotated[str, Header()] = "") -> None:
    _check_key(x_service_key, core.settings.artifacts_service_key)


def _ai_service(core: Services, x_service_key: Annotated[str, Header()] = "") -> None:
    _check_key(x_service_key, core.settings.ai_service_key)


def _source(request: Request) -> str:
    return limits.network(request.client.host if request.client else None)


def _limited(rule: limits.Rule) -> Any:
    """Allow so many requests per network address. Behind a proxy, see FORWARDED_ALLOW_IPS in docs/deployment.md."""

    def spend(ctx: Ctx, core: Services, request: Request) -> None:
        _spend(ctx, core, rule, _source(request))

    return Depends(spend)


def _spend(ctx: Ctx, core: Core, rule: limits.Rule, subject: str) -> int:
    with ctx.transaction() as session:
        return limits.spend(session, core.settings.analytics_pseudonym_key, rule, subject)


def _clear(ctx: Ctx, core: Core, rule: limits.Rule, subject: str) -> None:
    with ctx.transaction() as session:
        limits.clear(session, core.settings.analytics_pseudonym_key, rule, subject)


@contextmanager
def _code_attempt(ctx: Ctx, core: Core, user_id: UUID, code: SecretStr | None) -> Iterator[None]:
    """Limit guesses of the 6-digit code. Recovery codes are too long to guess, so they work even when it is reached."""
    if code is None or not mfa.is_one_time(code.get_secret_value()):
        yield
        return
    hits = _spend(ctx, core, "code", str(user_id))
    try:
        yield
    except ProblemError as error:
        if error.code == "wrong_code" and hits == limits.RULES["code"][0]:
            with ctx.transaction() as session:
                address = accounts.get_user(session, user_id).email or ""
            mail.send(core.mail, core.settings, address, "code_guessing")
        raise
    _clear(ctx, core, "code", str(user_id))


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


NoStore = Depends(_no_store)

router = APIRouter(prefix="/api/v1")

# --- accounts ---------------------------------------------------------------------------------------------------------


@router.post("/auth/register", status_code=202, tags=["accounts"], dependencies=[_limited("register")])
def register(ctx: Ctx, core: Services, later: BackgroundTasks, body: accounts.RegisterRequest) -> None:
    """The answer is the same when the address already has an account. The email says which it was."""
    breaches.refuse_known(core.settings, core.http, body.password)
    _spend(ctx, core, "address", body.email)
    with ctx.transaction() as session:
        token = accounts.register(session, body)
    purpose: mail.Purpose = "verify_email" if token else "account_exists"
    later.add_task(mail.send, core.mail, core.settings, body.email, purpose, token)


def _sign_in(
    ctx: Ctx, core: Core, request: Request, body: accounts.LoginRequest, *, reactivate: bool = False
) -> accounts.SessionToken | accounts.MfaChallenge:
    with ctx.transaction() as session:
        device = accounts.known_device(session, body)
    # Counted whether or not the account exists, so the limits reveal nothing.
    rule: limits.Rule = "device" if device else "account_network"
    subject = device or f"{body.email} {_source(request)}"
    _spend(ctx, core, rule, subject)
    if not device:
        _spend(ctx, core, "account", body.email)
    with ctx.transaction() as session:
        found = accounts.login(session, body, known=device is not None, reactivate=reactivate)
    if found is None:
        raise ProblemError(401, "login_failed", "The email or password is wrong, or the email is not confirmed.")
    _clear(ctx, core, rule, subject)
    return found


@router.post("/auth/login", tags=["accounts"], dependencies=[_limited("sign_in"), NoStore])
def login(
    ctx: Ctx, core: Services, request: Request, body: accounts.LoginRequest
) -> accounts.SessionToken | accounts.MfaChallenge:
    """An account with a second factor gets a challenge for `/auth/mfa` in place of a session."""
    return _sign_in(ctx, core, request, body)


@router.post("/auth/reactivate", tags=["accounts"], dependencies=[_limited("sign_in"), NoStore])
def reactivate_account(
    ctx: Ctx, core: Services, request: Request, body: accounts.LoginRequest
) -> accounts.SessionToken | accounts.MfaChallenge:
    """Sign in, and open the account again if its owner had deactivated it."""
    return _sign_in(ctx, core, request, body, reactivate=True)


@router.post("/auth/mfa", tags=["accounts"], dependencies=[_limited("link"), NoStore])
def finish_sign_in(ctx: Ctx, core: Services, later: BackgroundTasks, body: accounts.MfaLogin) -> accounts.SessionToken:
    """Finish signing in with a code from the authenticator app, or a recovery code."""
    with ctx.transaction() as session:
        user_id = accounts.challenged(session, body)
    with _code_attempt(ctx, core, user_id, body.code), ctx.transaction() as session:
        token, recovered = accounts.finish_login(session, core.settings, body)
    if recovered:
        later.add_task(mail.send, core.mail, core.settings, recovered, "recovery_code_used")
    return token


@router.post("/auth/logout", status_code=204, tags=["accounts"])
def logout(ctx: Ctx, _: User, request: Request) -> None:
    with ctx.transaction() as session:
        security.revoke_token(session, bearer(request))


@router.post("/auth/logout-everywhere", status_code=204, tags=["accounts"])
def logout_everywhere(ctx: Ctx, user: User) -> None:
    with ctx.transaction() as session:
        security.revoke(session, user.user_id, "session", "mfa_challenge")


def _mail_link(ctx: Ctx, core: Core, email: str, purpose: Literal["verify_email", "reset_password"]) -> None:
    """Runs after the response, so that its timing does not reveal whether the account exists."""
    with ctx.transaction() as session:
        link = accounts.new_link(session, email, purpose)
    if link:
        mail.send(core.mail, core.settings, link[0], purpose, link[1])


@router.post("/auth/verify-email/resend", status_code=202, tags=["accounts"], dependencies=[_limited("email")])
def resend_verification(ctx: Ctx, core: Services, later: BackgroundTasks, body: accounts.EmailRequest) -> None:
    _spend(ctx, core, "address", body.email)
    later.add_task(_mail_link, ctx, core, body.email, "verify_email")


@router.post("/auth/verify-email", tags=["accounts"], dependencies=[_limited("link"), NoStore])
def verify_email(ctx: Ctx, body: accounts.VerifyRequest) -> accounts.SessionToken:
    """Confirm the address with the link and the password, and sign in."""
    with ctx.transaction() as session:
        return accounts.verify_email(session, body)


@router.post("/auth/forgot-password", status_code=202, tags=["accounts"], dependencies=[_limited("email")])
def forgot_password(ctx: Ctx, core: Services, later: BackgroundTasks, body: accounts.EmailRequest) -> None:
    # Counted apart from other emails, so that a stranger cannot use up the owner's way back in.
    _spend(ctx, core, "address", f"reset {body.email}")
    later.add_task(_mail_link, ctx, core, body.email, "reset_password")


@router.post("/auth/reset-password", tags=["accounts"], dependencies=[_limited("link"), NoStore])
def reset_password(
    ctx: Ctx, core: Services, later: BackgroundTasks, body: accounts.ResetRequest
) -> accounts.PasswordReset:
    """Signs out every device. Signing in still needs the second factor, if the account has one."""
    breaches.refuse_known(core.settings, core.http, body.new_password)
    with ctx.transaction() as session:
        done, address = accounts.reset_password(session, body)
    later.add_task(mail.send, core.mail, core.settings, address, "password_changed")
    return done


@router.get("/me", tags=["accounts"])
def me(ctx: Ctx, user: User) -> accounts.Me:
    with ctx.transaction() as session:
        return accounts.me(session, user)


@router.post("/me/password", tags=["accounts"], dependencies=[NoStore])
def change_password(
    ctx: Ctx,
    core: Services,
    user: User,
    request: Request,
    later: BackgroundTasks,
    body: accounts.ChangePasswordRequest,
) -> accounts.SessionToken:
    """Signs out every device and returns a new session for this one."""
    _spend(ctx, core, "password", str(user.user_id))
    breaches.refuse_known(core.settings, core.http, body.new_password)
    with ctx.transaction() as session:
        mfa_at = accounts.mfa_time(session, bearer(request))
        token, address = accounts.change_password(session, user.user_id, body, mfa_at)
    later.add_task(mail.send, core.mail, core.settings, address, "password_changed")
    return token


@router.post("/me/email", status_code=202, tags=["accounts"])
def change_email(
    ctx: Ctx, core: Services, user: User, later: BackgroundTasks, body: accounts.ChangeEmailRequest
) -> None:
    """Sends a link to the new address. The old one stays in use until the link is confirmed."""
    _spend(ctx, core, "password", str(user.user_id))
    _spend(ctx, core, "address", body.new_email)
    with ctx.transaction() as session:
        token = accounts.request_email_change(session, user.user_id, body)
    purpose: mail.Purpose = "change_email" if token else "account_exists"
    later.add_task(mail.send, core.mail, core.settings, body.new_email, purpose, token)


@router.post("/me/email/confirm", tags=["accounts"], dependencies=[NoStore])
def confirm_email_change(
    ctx: Ctx, core: Services, user: User, request: Request, later: BackgroundTasks, body: accounts.TokenRequest
) -> accounts.SessionToken:
    """Signs out every device and returns a new session for this one."""
    with ctx.transaction() as session:
        mfa_at = accounts.mfa_time(session, bearer(request))
        token, old = accounts.confirm_email_change(session, user.user_id, body, mfa_at)
    later.add_task(mail.send, core.mail, core.settings, old, "email_changed")
    return token


@router.post("/me/mfa/start", tags=["accounts"], dependencies=[NoStore])
def start_mfa(ctx: Ctx, core: Services, user: User, body: accounts.MfaStartRequest) -> accounts.MfaStart:
    """Set up an authenticator app, or replace the current one. Nothing changes until it is confirmed."""
    _spend(ctx, core, "password", str(user.user_id))
    with _code_attempt(ctx, core, user.user_id, body.code), ctx.transaction() as session:
        return accounts.start_mfa(session, core.settings, user.user_id, body)


@router.post("/me/mfa/confirm", tags=["accounts"], dependencies=[NoStore])
def confirm_mfa(
    ctx: Ctx, core: Services, user: User, later: BackgroundTasks, body: accounts.MfaConfirm
) -> accounts.MfaEnabled:
    """Turn it on with a code from the new app. Signs out every device and returns a new session for this one."""
    _spend(ctx, core, "password", str(user.user_id))
    with ctx.transaction() as session:
        done, address = accounts.confirm_mfa(session, core.settings, user.user_id, body)
    later.add_task(mail.send, core.mail, core.settings, address, "mfa_changed")
    return done


@router.post("/me/mfa/recovery-codes", tags=["accounts"], dependencies=[NoStore])
def replace_recovery_codes(
    ctx: Ctx, core: Services, user: User, later: BackgroundTasks, body: accounts.MfaChange
) -> accounts.RecoveryCodes:
    """Make new recovery codes. The old ones stop working."""
    _spend(ctx, core, "password", str(user.user_id))
    with _code_attempt(ctx, core, user.user_id, body.code), ctx.transaction() as session:
        codes, address = accounts.replace_recovery_codes(session, core.settings, user.user_id, body)
    later.add_task(mail.send, core.mail, core.settings, address, "mfa_changed")
    return codes


@router.post("/me/mfa/disable", tags=["accounts"], dependencies=[NoStore])
def disable_mfa(
    ctx: Ctx, core: Services, user: User, later: BackgroundTasks, body: accounts.MfaChange
) -> accounts.SessionToken:
    """Not for staff. Signs out every device and returns a new session for this one."""
    _spend(ctx, core, "password", str(user.user_id))
    with _code_attempt(ctx, core, user.user_id, body.code), ctx.transaction() as session:
        token, address = accounts.disable_mfa(session, core.settings, user.user_id, body)
    later.add_task(mail.send, core.mail, core.settings, address, "mfa_changed")
    return token


@router.post("/me/deactivate", status_code=204, tags=["accounts"])
def deactivate_account(ctx: Ctx, core: Services, user: User, body: accounts.PasswordConfirmation) -> None:
    _spend(ctx, core, "password", str(user.user_id))
    with ctx.transaction() as session:
        accounts.deactivate(session, user.user_id, body)


@router.post("/me/delete", status_code=202, tags=["accounts"])
def delete_account(
    ctx: Ctx, core: Services, user: User, later: BackgroundTasks, body: accounts.DeleteAccountRequest
) -> None:
    _spend(ctx, core, "password", str(user.user_id))
    with ctx.transaction() as session:
        accounts.request_erasure(session, user.user_id, body)
        github = accounts.github_stored_token(session, core.settings, user.user_id)
    if github:
        later.add_task(accounts.github_revoke, core.settings, github, core.http)


@router.put("/me/developer-profile", tags=["accounts"])
def save_developer_profile(ctx: Ctx, user: User, body: accounts.ProfileRequest) -> accounts.DeveloperView:
    with ctx.transaction() as session:
        return accounts.save_profile(session, user.user_id, body)


@router.post("/me/github/start", tags=["accounts"])
def start_github_link(ctx: Ctx, core: Services, user: User) -> accounts.GithubStart:
    with ctx.transaction() as session:
        return accounts.github_start(session, core.settings, user.user_id)


@router.post("/me/github/finish", status_code=204, tags=["accounts"])
def finish_github_link(ctx: Ctx, core: Services, user: User, body: accounts.GithubCallback) -> None:
    with ctx.transaction() as session:
        verifier = accounts.github_check_state(session, user.user_id, body.state.get_secret_value())
    found = accounts.github_fetch(core.settings, body.code.get_secret_value(), verifier, core.http)
    with ctx.transaction() as session:
        accounts.github_save(session, core.settings, user.user_id, found)


@router.delete("/me/github", status_code=204, tags=["accounts"])
def unlink_github(ctx: Ctx, core: Services, user: User, later: BackgroundTasks) -> None:
    with ctx.transaction() as session:
        token = accounts.github_stored_token(session, core.settings, user.user_id)
        accounts.github_unlink(session, user.user_id)
    if token:
        later.add_task(accounts.github_revoke, core.settings, token, core.http)


@router.get("/developers/{username}", tags=["catalogue"])
def get_developer(ctx: Ctx, username: str) -> accounts.PublicDeveloper:
    with ctx.transaction() as session:
        return accounts.developer(session, username)


@router.get("/catalogue", tags=["catalogue"])
def list_catalogue(ctx: Ctx, query: Annotated[catalogue.CatalogueQuery, Query()]) -> catalogue.Catalogue:
    with ctx.transaction() as session:
        return catalogue.catalogue(session, query)


@router.get("/catalogue/taxonomy", tags=["catalogue"])
def get_taxonomy() -> catalogue.Taxonomy:
    return catalogue.Taxonomy()


@router.get("/catalogue/{slug}", tags=["catalogue"])
def get_catalogue_page(ctx: Ctx, slug: str) -> catalogue.ProjectPage:
    with ctx.transaction() as session:
        return catalogue.page(session, slug)


# --- projects and their teams -----------------------------------------------------------------------------------------


@router.post("/projects", status_code=201, tags=["projects"])
def create_project(ctx: Ctx, core: Services, user: User, body: projects.ProjectRequest) -> projects.ProjectView:
    _spend(ctx, core, "project", str(user.user_id))
    with ctx.transaction() as session:
        return projects.create(session, user, body)


@router.get("/projects", tags=["projects"])
def list_my_projects(ctx: Ctx, user: User, page: Page = 1, page_size: PageSize = 20) -> list[projects.ProjectView]:
    """The projects you own or work on."""
    with ctx.transaction() as session:
        return projects.mine(session, user, page, page_size)


@router.get("/projects/{project_id}", tags=["projects"])
def get_project(ctx: Ctx, user: User, project_id: UUID) -> projects.ProjectView:
    with ctx.transaction() as session:
        return projects.get(session, user, project_id)


@router.patch("/projects/{project_id}", tags=["projects"])
def update_project(ctx: Ctx, user: User, project_id: UUID, body: projects.ProjectPatch) -> projects.ProjectView:
    """Only the fields you send change. Changes to a published project wait in `pending_changes` for a review."""
    with ctx.transaction() as session:
        return projects.patch(session, user, project_id, body)


@router.delete("/projects/{project_id}/pending-changes", tags=["projects"])
def discard_pending_changes(ctx: Ctx, user: User, project_id: UUID) -> projects.ProjectView:
    with ctx.transaction() as session:
        return projects.discard_changes(session, user, project_id)


@router.get("/projects/{project_id}/collaborators", tags=["projects"])
def list_collaborators(ctx: Ctx, user: User, project_id: UUID) -> list[projects.CollaboratorView]:
    with ctx.transaction() as session:
        return projects.collaborators(session, user, project_id)


@router.put("/projects/{project_id}/collaborators/{user_id}", status_code=204, tags=["projects"])
def change_collaborator(
    ctx: Ctx, user: User, project_id: UUID, user_id: UUID, body: projects.CollaboratorRequest
) -> None:
    with ctx.transaction() as session:
        projects.set_role(session, user, project_id, user_id, body)


@router.delete("/projects/{project_id}/collaborators/{user_id}", status_code=204, tags=["projects"])
def remove_collaborator(ctx: Ctx, user: User, project_id: UUID, user_id: UUID) -> None:
    """The owner removes a collaborator. Collaborators may remove themselves."""
    with ctx.transaction() as session:
        projects.remove(session, user, project_id, user_id)


@router.get("/projects/{project_id}/invitations", tags=["projects"])
def list_project_invitations(ctx: Ctx, user: User, project_id: UUID) -> list[projects.InvitationView]:
    with ctx.transaction() as session:
        return projects.invitations(session, user, project_id)


@router.post("/projects/{project_id}/invitations", status_code=201, tags=["projects"])
def invite_collaborator(
    ctx: Ctx, core: Services, user: User, project_id: UUID, body: projects.InvitationRequest
) -> projects.InvitationView:
    _spend(ctx, core, "invitation", str(user.user_id))
    with ctx.transaction() as session:
        return projects.invite(session, user, project_id, body)


@router.delete("/projects/{project_id}/invitations/{invitation_id}", status_code=204, tags=["projects"])
def withdraw_invitation(ctx: Ctx, user: User, project_id: UUID, invitation_id: UUID) -> None:
    with ctx.transaction() as session:
        projects.withdraw(session, user, project_id, invitation_id)


@router.get("/invitations", tags=["projects"])
def list_my_invitations(ctx: Ctx, user: User) -> list[projects.MyInvitation]:
    with ctx.transaction() as session:
        return projects.my_invitations(session, user)


@router.post("/invitations/{invitation_id}/accept", status_code=204, tags=["projects"])
def accept_invitation(ctx: Ctx, user: User, invitation_id: UUID) -> None:
    with ctx.transaction() as session:
        projects.answer(session, user, invitation_id, accept=True)


@router.post("/invitations/{invitation_id}/decline", status_code=204, tags=["projects"])
def decline_invitation(ctx: Ctx, user: User, invitation_id: UUID) -> None:
    with ctx.transaction() as session:
        projects.answer(session, user, invitation_id, accept=False)


# --- publishing -------------------------------------------------------------------------------------------------------


@router.get("/projects/{project_id}/files", tags=["publishing"])
def list_files(ctx: Ctx, user: User, project_id: UUID) -> list[evidence.ReportView]:
    """What Person 3's checks found out about the project's files, newest first."""
    with ctx.transaction() as session:
        return evidence.reports(session, user, project_id)


@router.get("/projects/{project_id}/releases", tags=["releases"])
def list_releases(
    ctx: Ctx, user: User, project_id: UUID, page: Page = 1, page_size: PageSize = 50
) -> list[releases.ReleaseView]:
    with ctx.transaction() as session:
        return releases.of_project(session, user, project_id, page, page_size)


@router.post("/projects/{project_id}/releases", status_code=201, tags=["releases"])
def create_release(ctx: Ctx, user: User, project_id: UUID, body: releases.ReleaseRequest) -> releases.ReleaseView:
    with ctx.transaction() as session:
        return releases.create(session, user, project_id, body)


@router.patch("/projects/{project_id}/releases/{release_id}", tags=["releases"])
def update_release(
    ctx: Ctx, user: User, project_id: UUID, release_id: UUID, body: releases.ReleasePatch
) -> releases.ReleaseView:
    with ctx.transaction() as session:
        return releases.patch(session, user, project_id, release_id, body)


@router.post("/projects/{project_id}/releases/{release_id}/withdraw", tags=["releases"])
def withdraw_release(ctx: Ctx, user: User, project_id: UUID, release_id: UUID) -> releases.ReleaseView:
    with ctx.transaction() as session:
        return releases.withdraw(session, user, project_id, release_id)


@router.get("/licences", tags=["offers"])
def list_licences() -> list[licences.Licence]:
    """Standard licences for offers. Developers can also write their own terms."""
    return list(licences.LICENCES.values())


@router.get("/projects/{project_id}/offers", tags=["offers"])
def list_offers(ctx: Ctx, user: User, project_id: UUID) -> list[offers.OfferView]:
    with ctx.transaction() as session:
        return offers.of_project(session, user, project_id)


@router.post("/projects/{project_id}/offers", status_code=201, tags=["offers"])
def create_offer(ctx: Ctx, core: Services, user: User, project_id: UUID, body: offers.OfferRequest) -> offers.OfferView:
    _spend(ctx, core, "offer", str(user.user_id))
    with ctx.transaction() as session:
        return offers.create(session, core.settings, user, project_id, body)


@router.put("/projects/{project_id}/offers/{offer_id}", tags=["offers"])
def replace_offer(
    ctx: Ctx, core: Services, user: User, project_id: UUID, offer_id: UUID, body: offers.OfferRequest
) -> offers.OfferView:
    """Only while it is a draft."""
    with ctx.transaction() as session:
        return offers.replace(session, core.settings, user, project_id, offer_id, body)


@router.post("/projects/{project_id}/offers/{offer_id}/reprice", status_code=201, tags=["offers"])
def reprice_offer(
    ctx: Ctx, core: Services, user: User, project_id: UUID, offer_id: UUID, body: offers.Price
) -> offers.OfferView:
    """The same reviewed terms for a new price, as a new offer. The old one ends."""
    _spend(ctx, core, "offer", str(user.user_id))
    with ctx.transaction() as session:
        return offers.reprice(session, core.settings, user, project_id, offer_id, body)


@router.post("/projects/{project_id}/offers/{offer_id}/retire", tags=["offers"])
def retire_offer(ctx: Ctx, user: User, project_id: UUID, offer_id: UUID) -> offers.OfferView:
    with ctx.transaction() as session:
        return offers.retire(session, user, project_id, offer_id)


@router.get("/projects/{project_id}/suggestions", tags=["publishing"])
def get_suggestions(ctx: Ctx, user: User, project_id: UUID) -> evidence.Suggestions:
    with ctx.transaction() as session:
        return evidence.suggestions(session, user, project_id)


@router.post("/projects/{project_id}/analysis", status_code=202, tags=["publishing"])
def request_analysis(ctx: Ctx, core: Services, user: User, project_id: UUID) -> None:
    """Ask the AI service for suggestions. They appear under `suggestions` when it is done."""
    with ctx.transaction() as session:
        evidence.request_analysis(session, user, project_id)
        limits.spend(session, core.settings.analytics_pseudonym_key, "analysis", str(project_id))


@router.post("/projects/{project_id}/proposals/{proposal_id}/decision", tags=["publishing"])
def decide_proposal(
    ctx: Ctx, user: User, project_id: UUID, proposal_id: UUID, body: evidence.ProposalDecision
) -> evidence.ProposalView:
    with ctx.transaction() as session:
        return evidence.decide_proposal(session, user, project_id, proposal_id, body)


@router.post("/projects/{project_id}/questions/{question_id}/answer", tags=["publishing"])
def answer_question(
    ctx: Ctx, user: User, project_id: UUID, question_id: UUID, body: evidence.AnswerRequest
) -> evidence.QuestionView:
    with ctx.transaction() as session:
        return evidence.answer(session, user, project_id, question_id, body)


@router.get("/projects/{project_id}/submissions", tags=["publishing"])
def list_submissions(ctx: Ctx, user: User, project_id: UUID) -> list[publishing.SubmissionView]:
    with ctx.transaction() as session:
        return publishing.history(session, user, project_id)


@router.post("/projects/{project_id}/submissions", status_code=201, tags=["publishing"])
def submit_project(
    ctx: Ctx, core: Services, user: User, project_id: UUID, body: publishing.SubmitRequest
) -> publishing.SubmissionView:
    _spend(ctx, core, "submission", str(user.user_id))
    with ctx.transaction() as session:
        return publishing.submit(session, core.settings, user, project_id, body)


@router.post("/projects/{project_id}/withdraw", tags=["publishing"])
def withdraw_submission(ctx: Ctx, user: User, project_id: UUID) -> publishing.SubmissionView:
    with ctx.transaction() as session:
        return publishing.withdraw(session, user, project_id)


@router.post("/projects/{project_id}/publish", tags=["publishing"])
def publish_project(ctx: Ctx, core: Services, user: User, project_id: UUID) -> publishing.SubmissionView:
    with ctx.transaction() as session:
        return publishing.publish(session, core.settings, user, project_id)


@router.post("/projects/{project_id}/archive", tags=["publishing"])
def archive_project(ctx: Ctx, user: User, project_id: UUID) -> projects.ProjectView:
    with ctx.transaction() as session:
        return publishing.archive(session, user, project_id)


@router.post("/projects/{project_id}/restore", tags=["publishing"])
def restore_project(ctx: Ctx, user: User, project_id: UUID) -> projects.ProjectView:
    with ctx.transaction() as session:
        return publishing.restore(session, user, project_id)


@router.get("/submissions", tags=["publishing"])
def list_review_queue(
    ctx: Ctx, user: Moderator, status: publishing.ReviewStatus = "submitted", page: Page = 1, page_size: PageSize = 50
) -> list[publishing.StaffSubmission]:
    with ctx.transaction() as session:
        return publishing.queue(session, user, status, page, page_size)


@router.get("/submissions/{submission_id}", tags=["publishing"])
def get_submission(ctx: Ctx, user: Moderator, submission_id: UUID) -> publishing.SubmissionDetail:
    with ctx.transaction() as session:
        return publishing.detail(session, user, submission_id)


@router.post("/submissions/{submission_id}/start-review", tags=["publishing"])
def start_review(ctx: Ctx, user: Moderator, submission_id: UUID) -> publishing.StaffSubmission:
    with ctx.transaction() as session:
        return publishing.start_review(session, user, submission_id)


@router.post("/submissions/{submission_id}/decision", tags=["publishing"])
def decide_submission(
    ctx: Ctx, core: Services, user: Moderator, submission_id: UUID, body: publishing.DecisionRequest
) -> publishing.StaffSubmission:
    with ctx.transaction() as session:
        return publishing.decide(session, core.settings, user, submission_id, body)


# --- orders -----------------------------------------------------------------------------------------------------------

IdempotencyKey = Annotated[
    str, Header(min_length=8, max_length=100, description="New for each order, and the same when you repeat a request")
]
MAX_WEBHOOK = 256 * 1024


@router.post("/orders", status_code=201, tags=["orders"])
def place_order(
    ctx: Ctx, core: Services, user: User, body: orders.OrderRequest, idempotency_key: IdempotencyKey
) -> orders.OrderPlaced:
    """The prices, the total and the terms come from us, never from the caller. Repeat it if anything fails."""
    _spend(ctx, core, "order", str(user.user_id))
    provider = core.payments
    with ctx.transaction() as session:
        placed = orders.place(session, core.settings, user, body, idempotency_key, provider.name if provider else None)
        order_id = placed.order_id
    url = orders.open_checkout(ctx.engine, provider, order_id) if provider else None
    with ctx.transaction() as session:
        return orders.OrderPlaced(order=orders.get(session, user, order_id), checkout_url=url)


@router.get("/orders", tags=["orders"], dependencies=[NoStore])
def list_orders(ctx: Ctx, user: User, page: Page = 1, page_size: PageSize = 50) -> list[orders.OrderView]:
    with ctx.transaction() as session:
        return orders.mine(session, user, page, page_size)


@router.get("/orders/{order_id}", tags=["orders"], dependencies=[NoStore])
def get_order(ctx: Ctx, user: User, order_id: UUID) -> orders.OrderView:
    """Ask here after the buyer returns from the provider. Only `paid` means paid."""
    with ctx.transaction() as session:
        return orders.get(session, user, order_id)


@router.post("/orders/{order_id}/cancel", tags=["orders"])
def cancel_order(ctx: Ctx, core: Services, user: User, order_id: UUID) -> orders.OrderView:
    with ctx.transaction() as session:
        cancelled, ref = orders.cancel(session, user, order_id)
    if core.payments:
        orders.close_checkout(core.payments, order_id, ref)
    return cancelled


@router.get("/me/earnings", tags=["orders"])
def get_earnings(ctx: Ctx, user: User) -> list[refunds.Earnings]:
    with ctx.transaction() as session:
        return refunds.earnings(session, user.user_id)


@router.get("/me/payouts", tags=["orders"])
def list_payouts(ctx: Ctx, user: User, page: Page = 1, page_size: PageSize = 50) -> list[refunds.PayoutView]:
    with ctx.transaction() as session:
        return refunds.payouts(session, user.user_id, page, page_size)


@router.get("/me/entitlements", tags=["orders"], dependencies=[NoStore])
def list_entitlements(
    ctx: Ctx, user: User, page: Page = 1, page_size: PageSize = 50
) -> list[entitlements.EntitlementView]:
    """What the person may download, also when the project is no longer in the catalogue."""
    with ctx.transaction() as session:
        return entitlements.mine(session, user, page, page_size)


@router.post("/orders/{order_id}/refunds", status_code=201, tags=["orders"])
def request_refund(ctx: Ctx, user: User, order_id: UUID, body: refunds.RefundRequest) -> refunds.RefundView:
    """An administrator answers. A refund ends further downloads of what is paid back in full."""
    with ctx.transaction() as session:
        return refunds.request(session, user, order_id, body)


@router.get("/orders/{order_id}/refunds", tags=["orders"], dependencies=[NoStore])
def list_order_refunds(ctx: Ctx, user: User, order_id: UUID) -> list[refunds.RefundView]:
    with ctx.transaction() as session:
        return refunds.of_order(session, user, order_id)


async def _webhook_body(request: Request) -> bytes:
    body = bytearray()
    async for part in request.stream():
        body += part
        if len(body) > MAX_WEBHOOK:
            raise ProblemError(413, "too_large", "The message is too large.")
    return bytes(body)


@router.post("/payments/{provider}/webhook", status_code=204, tags=["orders"])
def receive_payment_webhook(
    ctx: Ctx, core: Services, request: Request, provider: str, body: Annotated[bytes, Depends(_webhook_body)]
) -> None:
    """For the payment provider only. The signature over the raw body is what proves who sent it."""
    if core.payments is None or core.payments.name != provider:
        raise ProblemError(404, "not_found", "There is no such provider.")
    notice = core.payments.read_webhook(request.headers, body)
    if notice:
        with ctx.transaction() as session:
            if orders.process(session, provider, notice) == "too_early":
                raise ProblemError(409, "too_early", "The payment is not known yet. Send this again later.")


# --- administration ---------------------------------------------------------------------------------------------------


@router.put("/admin/users/{user_id}/role", status_code=204, tags=["admin"])
def set_user_role(ctx: Ctx, admin: Administrator, user_id: UUID, body: accounts.RoleRequest) -> None:
    with ctx.transaction() as session:
        accounts.set_role(session, admin.user_id, user_id, body)


@router.post("/admin/users/{user_id}/mfa/reset", status_code=204, tags=["admin"])
def reset_mfa(
    ctx: Ctx,
    core: Services,
    admin: Administrator,
    later: BackgroundTasks,
    user_id: UUID,
    body: accounts.MfaResetRequest,
) -> None:
    """For someone who lost their authenticator and recovery codes. Check who they are first. Removes a staff role."""
    with ctx.transaction() as session:
        address = accounts.reset_mfa(session, admin.user_id, user_id, body)
    later.add_task(mail.send, core.mail, core.settings, address, "mfa_changed")


@router.put("/admin/users/{user_id}/status", status_code=204, tags=["admin"])
def set_user_status(ctx: Ctx, admin: Administrator, user_id: UUID, body: accounts.StatusRequest) -> None:
    with ctx.transaction() as session:
        accounts.set_status(session, admin.user_id, user_id, body.status, body.reason_code)


@router.get("/admin/moderation/decisions/{decision_id}/enforcement", tags=["admin"])
def get_enforcement(ctx: Ctx, admin: Administrator, decision_id: UUID) -> enforcement.Enforcement:
    """Whether a decision about a person or project, or its reversal, is pending, failed or completed."""
    with ctx.transaction() as session:
        return enforcement.state(session, decision_id)


@router.put("/admin/projects/{project_id}/status", status_code=204, tags=["admin"])
def set_project_status(ctx: Ctx, admin: Administrator, project_id: UUID, body: publishing.ProjectStatusRequest) -> None:
    """For emergencies. A moderation case is the usual way, because the owner can appeal it."""
    with ctx.transaction() as session:
        publishing.set_project_status(session, admin, project_id, body)


@router.get("/admin/refunds", tags=["admin"], dependencies=[NoStore])
def list_refunds(
    ctx: Ctx, _: Administrator, status: refunds.RefundStatus = "requested", page: Page = 1, page_size: PageSize = 50
) -> list[refunds.AdminRefundView]:
    """`failed` ones need a person: the provider could not pay them."""
    with ctx.transaction() as session:
        return refunds.listed(session, status, page, page_size)


def _send_refund(ctx: Ctx, core: Core, refund: refunds.RefundView) -> None:
    if core.payments and refund.status == "approved":
        refunds.send(ctx.engine, core.payments, refund.refund_id)


@router.post("/admin/refunds/{refund_id}/decision", tags=["admin"])
def decide_refund(
    ctx: Ctx, core: Services, admin: Administrator, refund_id: UUID, body: refunds.RefundDecision
) -> refunds.RefundView:
    """`approved` is a promise; `completed` means that the provider confirmed the money."""
    with ctx.transaction() as session:
        decided = refunds.decide(session, admin, refund_id, body, core.payments.name if core.payments else None)
    _send_refund(ctx, core, decided)
    return decided


@router.post("/admin/orders/{order_id}/refunds", status_code=201, tags=["admin"])
def start_refund(
    ctx: Ctx, core: Services, admin: Administrator, order_id: UUID, body: refunds.DirectRefund
) -> refunds.RefundView:
    with ctx.transaction() as session:
        started = refunds.start(session, admin, order_id, body, core.payments.name if core.payments else None)
    _send_refund(ctx, core, started)
    return started


@router.get("/admin/disputes", tags=["admin"])
def list_disputes(ctx: Ctx, _: Administrator, page: Page = 1, page_size: PageSize = 50) -> list[refunds.DisputeView]:
    """Open ones. Evidence is sent at the provider."""
    with ctx.transaction() as session:
        return refunds.disputes(session, page, page_size)


@router.get("/admin/balances", tags=["admin"])
def list_balances(ctx: Ctx, _: Administrator, page: Page = 1, page_size: PageSize = 50) -> list[refunds.Balance]:
    with ctx.transaction() as session:
        return refunds.balances(session, page, page_size)


@router.post("/admin/payouts", status_code=201, tags=["admin"])
def record_payout(ctx: Ctx, admin: Administrator, body: refunds.PayoutRequest) -> refunds.PayoutView:
    """Write down a transfer that was already made at the provider. This moves no money."""
    with ctx.transaction() as session:
        return refunds.record_payout(session, admin, body)


@router.get("/admin/payment-problems", tags=["admin"])
def list_payment_problems(
    ctx: Ctx, _: Administrator, page: Page = 1, page_size: PageSize = 50
) -> list[orders.PaymentProblem]:
    """Money that arrived but fits no order. Check it at the provider, and refund it there if needed."""
    with ctx.transaction() as session:
        return orders.problems(session, page, page_size)


@router.post("/admin/payment-problems/{payment_event_id}/solve", status_code=204, tags=["admin"])
def solve_payment_problem(ctx: Ctx, admin: Administrator, payment_event_id: UUID, body: orders.ProblemSolved) -> None:
    with ctx.transaction() as session:
        orders.solve(session, admin, payment_event_id, body)


@router.post("/admin/developers/{user_id}/verification", tags=["admin"])
def verify_developer(
    ctx: Ctx, admin: Administrator, user_id: UUID, body: accounts.VerificationRequest
) -> accounts.DeveloperView:
    with ctx.transaction() as session:
        return accounts.verify_developer(session, admin, user_id, body)


@router.get("/admin/developers/{user_id}/verifications", tags=["admin"])
def get_verifications(ctx: Ctx, admin: Administrator, user_id: UUID) -> list[accounts.VerificationView]:
    """Every decision about this developer, newest first, with the evidence and who decided."""
    with ctx.transaction() as session:
        return accounts.verifications(session, admin, user_id)


# --- for the other modules --------------------------------------------------------------------------------------------


@router.get(
    "/internal/users/{user_id}/github-token",
    tags=["internal"],
    dependencies=[Depends(_artifacts_service), NoStore],
)
def get_github_token(ctx: Ctx, core: Services, user_id: UUID) -> accounts.GithubToken:
    with ctx.transaction() as session:
        return accounts.github_token(session, core.settings, user_id)


@router.post(
    "/internal/projects/{project_id}/access", tags=["internal"], dependencies=[Depends(_artifacts_service), NoStore]
)
def check_project_access(ctx: Ctx, user: User, project_id: UUID) -> projects.ProjectAccess:
    """Ask before every upload or import, with the person's own token. Go ahead only when `can_edit` is true."""
    with ctx.transaction() as session:
        return projects.access(session, user.user_id, project_id)


@router.post("/internal/downloads", tags=["internal"], dependencies=[Depends(_artifacts_service), NoStore])
def authorize_download(
    ctx: Ctx, core: Services, user: User, body: entitlements.DownloadRequest
) -> entitlements.DownloadDecision:
    """Ask before every download, with the person's own token. Send the file only when `allowed` is true."""
    _spend(ctx, core, "download", str(user.user_id))
    with ctx.transaction() as session:
        return entitlements.authorize(session, user, body)


@router.put(
    "/internal/projects/{project_id}/files/{artifact_id}",
    tags=["internal"],
    dependencies=[Depends(_artifacts_service)],
)
def record_file_report(ctx: Ctx, project_id: UUID, artifact_id: UUID, body: evidence.Report) -> evidence.ReportView:
    """Send it after the upload and after every check. The answer is the newest report, which may not be this one."""
    with ctx.transaction() as session:
        return evidence.record_report(session, project_id, artifact_id, body)


@router.get("/internal/projects/{project_id}/analysis", tags=["internal"], dependencies=[Depends(_ai_service), NoStore])
def get_analysis_context(ctx: Ctx, project_id: UUID) -> evidence.AnalysisContext:
    with ctx.transaction() as session:
        return evidence.analysis_context(session, project_id)


@router.post("/internal/projects/{project_id}/analysis", tags=["internal"], dependencies=[Depends(_ai_service)])
def record_analysis(ctx: Ctx, project_id: UUID, body: evidence.Analysis) -> evidence.Suggestions:
    with ctx.transaction() as session:
        return evidence.record_analysis(session, project_id, body)
