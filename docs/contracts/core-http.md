# Core HTTP contract

Status: **proposed by Person 1, awaiting review by Persons 2, 3 and 4.** The full schemas are on `/docs` of a running API. A
test fails if this table and the code disagree. Person 4's routes are in [http.md](http.md) and run in the same process.

## Conventions

- People send `Authorization: Bearer <access_token>`. A session lasts 7 days, or 12 hours for staff. See
  [accounts and access](../p1/security.md) for roles, limits and examples.
- Signing in to an account with two-factor sign-in returns a `challenge` for `/auth/mfa`. Keep the `device_token` and send it
  with the next sign-in.
- Modules send `X-Service-Key`. The artifact service has its own key, which opens only its own routes.
- Errors are `application/problem+json` with a stable `code`.
- Keep `/api/v1/internal/` off the internet.

## Person 3: artifacts

`GET /internal/users/{user_id}/github-token` returns an active developer's linked token. `github_relink_needed` means the person has
to link GitHub again. It reads **public** repositories only: GitHub's scope for private ones also grants write access, so private
import needs a GitHub App. We decide that together.

Before every upload or import, call `POST /internal/projects/{project_id}/access` with your service key **and the person's own bearer
token**. Go ahead only when `can_edit` is true, and ask every time. See [projects and teams](../p1/projects.md).

## Not here yet

The [Phase 1 proposals](https://github.com/YushBytes/Startup/blob/efa2f6acf3d8b1ec69e3dcb85c6bea3764fc92a0/docs/contracts/core-http.md)
for AI suggestions, technical results and access checks still stand. Their routes come with later phases.

## Routes

| Method | Path | Access | Request | Response |
| --- | --- | --- | --- | --- |
| POST | `/api/v1/auth/register` | Anyone | `RegisterRequest` | - |
| POST | `/api/v1/auth/login` | Anyone | `LoginRequest` | `SessionToken` or `MfaChallenge` |
| POST | `/api/v1/auth/reactivate` | Anyone | `LoginRequest` | `SessionToken` or `MfaChallenge` |
| POST | `/api/v1/auth/mfa` | Anyone | `MfaLogin` | `SessionToken` |
| POST | `/api/v1/auth/logout` | Signed in | - | - |
| POST | `/api/v1/auth/logout-everywhere` | Signed in | - | - |
| POST | `/api/v1/auth/verify-email/resend` | Anyone | `EmailRequest` | - |
| POST | `/api/v1/auth/verify-email` | Anyone | `VerifyRequest` | `SessionToken` |
| POST | `/api/v1/auth/forgot-password` | Anyone | `EmailRequest` | - |
| POST | `/api/v1/auth/reset-password` | Anyone | `ResetRequest` | `PasswordReset` |
| GET | `/api/v1/me` | Signed in | - | `Me` |
| POST | `/api/v1/me/password` | Signed in | `ChangePasswordRequest` | `SessionToken` |
| POST | `/api/v1/me/email` | Signed in | `ChangeEmailRequest` | - |
| POST | `/api/v1/me/email/confirm` | Signed in | `TokenRequest` | `SessionToken` |
| POST | `/api/v1/me/mfa/start` | Signed in | `MfaStartRequest` | `MfaStart` |
| POST | `/api/v1/me/mfa/confirm` | Signed in | `MfaConfirm` | `MfaEnabled` |
| POST | `/api/v1/me/mfa/recovery-codes` | Signed in | `MfaChange` | `RecoveryCodes` |
| POST | `/api/v1/me/mfa/disable` | Signed in | `MfaChange` | `SessionToken` |
| POST | `/api/v1/me/deactivate` | Signed in | `PasswordConfirmation` | - |
| POST | `/api/v1/me/delete` | Signed in | `PasswordConfirmation` | - |
| PUT | `/api/v1/me/developer-profile` | Signed in | `ProfileRequest` | `DeveloperView` |
| POST | `/api/v1/me/github/start` | Signed in | - | `GithubStart` |
| POST | `/api/v1/me/github/finish` | Signed in | `GithubCallback` | - |
| DELETE | `/api/v1/me/github` | Signed in | - | - |
| GET | `/api/v1/developers/{username}` | Anyone | - | `PublicDeveloper` |
| POST | `/api/v1/projects` | Signed in | `ProjectRequest` | `ProjectView` |
| GET | `/api/v1/projects` | Signed in | - | list of `ProjectView` |
| GET | `/api/v1/projects/{project_id}` | Signed in | - | `ProjectView` |
| PATCH | `/api/v1/projects/{project_id}` | Signed in | `ProjectRequest` | `ProjectView` |
| GET | `/api/v1/projects/{project_id}/collaborators` | Signed in | - | list of `CollaboratorView` |
| PUT | `/api/v1/projects/{project_id}/collaborators/{user_id}` | Signed in | `CollaboratorRequest` | - |
| DELETE | `/api/v1/projects/{project_id}/collaborators/{user_id}` | Signed in | - | - |
| GET | `/api/v1/projects/{project_id}/invitations` | Signed in | - | list of `InvitationView` |
| POST | `/api/v1/projects/{project_id}/invitations` | Signed in | `InvitationRequest` | `InvitationView` |
| DELETE | `/api/v1/projects/{project_id}/invitations/{invitation_id}` | Signed in | - | - |
| GET | `/api/v1/invitations` | Signed in | - | list of `MyInvitation` |
| POST | `/api/v1/invitations/{invitation_id}/accept` | Signed in | - | - |
| POST | `/api/v1/invitations/{invitation_id}/decline` | Signed in | - | - |
| PUT | `/api/v1/admin/users/{user_id}/role` | Administrator | `RoleRequest` | - |
| POST | `/api/v1/admin/users/{user_id}/mfa/reset` | Administrator | `MfaResetRequest` | - |
| PUT | `/api/v1/admin/users/{user_id}/status` | Administrator | `StatusRequest` | - |
| GET | `/api/v1/admin/moderation/decisions/{decision_id}/enforcement` | Administrator | - | `Enforcement` |
| POST | `/api/v1/admin/developers/{user_id}/verification` | Administrator | `VerificationRequest` | `DeveloperView` |
| GET | `/api/v1/admin/developers/{user_id}/verifications` | Administrator | - | list of `VerificationView` |
| GET | `/api/v1/internal/users/{user_id}/github-token` | Artifact service | - | `GithubToken` |
| POST | `/api/v1/internal/projects/{project_id}/access` | Artifact service + signed in | - | `ProjectAccess` |
