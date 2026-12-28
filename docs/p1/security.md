# Accounts and access

Status: **proposed**. Written for Phase 2 and tested locally. Hosted CI, staging, real email delivery and a real GitHub app
are still to be checked. Routes are in the [HTTP contract](../contracts/core-http.md).

## How sign-in works

Signing in returns a random token, sent as `Authorization: Bearer`. The database keeps only its SHA-256 hash. Every request
reads the session, status and roles again, so a sign-out, suspension or role change applies at once. That is why these are
not JWTs: a JWT stays valid until it expires.

| Topic | Decision |
| --- | --- |
| Session length | 7 days, or 12 hours for moderators and administrators. Not extended by use, nor by a password change |
| New session | At sign-in, email confirmation, and changes of password, email or second factor. The changes end all other sessions. Gaining a staff role ends every session |
| Passwords | Argon2id, 19 MiB, 2 passes, 1 lane, as [OWASP](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html) recommends. 12 to 256 characters, and not known from a data breach. Older scrypt hashes are replaced at the next sign-in |
| Links | Single use and hashed. Confirm email: 24 hours. Reset password and change email: 1 hour |
| Cookies and CSRF | The API sets and reads no cookies, so another website cannot act for a visitor |
| CORS | Only `CORS_ORIGINS`, or `PUBLIC_BASE_URL` when that is empty. Credentials are never allowed |
| Secrets | Production refuses to start with local secrets, equal or short service keys, a localhost sender, or `FORWARDED_ALLOW_IPS=*` |

The website must keep the token out of URLs and logs. In browser storage a script injected into the page could read it, so
the website needs a strict Content-Security-Policy.

### Nobody can test which emails have an account

Sign-up, sign-in, resend and forgot-password answer the same way in both cases. The email says what happened. For this
reason an account cannot sign in until its email is confirmed, and an unconfirmed email looks like a wrong password.

### Confirming an email needs the password

Anyone can sign up with someone else's address. If the owner's click were enough, a stranger would own a confirmed account
and know its password. The owner can use "forgot password" instead. That replaces the password and cancels every session, link,
email change, authenticator setup and GitHub link in progress.

### Limits

Counted in PostgreSQL, so all API processes share them. The answer is 429 with `Retry-After`.

| What | Limit |
| --- | --- |
| Sign-in and reactivation, per network address | 30 in 5 minutes |
| Sign-up, per network address | 20 an hour |
| Resend and forgot-password, per network address | 20 an hour |
| Using a link, per network address | 30 in 5 minutes |
| Emails to one address | 5 an hour, and 5 password resets counted apart |
| Password checks while signed in, per person | 10 in 15 minutes |
| Sign-ins to one account from one network | 10 failures in an hour |
| Sign-ins to one account from all new devices together | 40 an hour |
| Sign-ins to one account from a known device | 10 failures in 15 minutes |
| New projects, and invitations, per developer | 30 and 50 a day |
| One-time codes, per person | 10 failures in a day. Recovery codes still work |

### Nobody can lock someone else out

Every sign-in returns a `device_token`. The website keeps it after signing out and sends it with the next sign-in. It is a random
value that gives no access and says nothing about the device. It ends after 90 days or when the password changes. This is the
"device cookie" that [OWASP](https://owasp.org/www-community/Slow_Down_Online_Guessing_Attacks_with_Device_Cookies) describes.

A stranger can use up the attempts of new devices, but not those of a known one. An owner without a known device resets the
password by email and gets a device token from that. Strangers cannot break this: reset emails have their own limit, and asking
for another link leaves the earlier ones valid until one is used.

### Passwords known from data breaches

New passwords are checked with [Have I Been Pwned](https://haveibeenpwned.com/API/v3#PwnedPasswords). It receives 5 of the 40
characters of the password's SHA-1 hash, never the password, the account or the person's address. The answer is padded, so its size
reveals nothing.

**If the service does not answer within about 3 seconds, the password is accepted** and `breached password check skipped` is logged. An
outage there must not stop sign-ups and password resets. Set an alert on that message. `BREACHED_PASSWORD_CHECK=false` turns it off.

## Two-factor sign-in

Codes come from an authenticator app ([RFC 6238](https://www.rfc-editor.org/rfc/rfc6238)), checked with
[pyotp](https://pyauth.github.io/pyotp/). It is optional for customers and developers, and required for moderators and administrators:
without it a role cannot be granted, and a session that did not pass it has no staff rights.

| Step | What happens |
| --- | --- |
| Turn on | `/me/mfa/start` with the password returns a secret for a QR code. `/me/mfa/confirm` with a code turns it on, returns 10 recovery codes once, and ends all other sessions |
| Sign in | `/auth/login` returns a `challenge` in place of a session. `/auth/mfa` exchanges it and a code for a session, within 5 minutes |
| Replace the app | The same as turning on, plus a code from the old app or a recovery code. The old app works until the new one is confirmed |
| Turn off, or get new recovery codes | Password and a code. Staff cannot turn it off |
| Lost app | Sign in with a recovery code, then replace the app |
| Lost app and recovery codes | An administrator checks who is asking and uses `/admin/users/{user_id}/mfa/reset`. This ends all sessions and removes a staff role |
| Lost by the only administrator | An operator runs `core-api reset-mfa` |

- Each code works once, also when sent twice at the same moment. One 30-second step early or late is accepted.
- The secret is encrypted with `MFA_ENCRYPTION_KEYS`. Recovery codes have 120 random bits, are stored as hashes and work once.
- A password reset does not remove the second factor and signs nobody in. GitHub never signs anyone in.
- A role is granted only after the person has turned it on. Otherwise a stolen password would be enough: the thief could add their own app.
- Changes and used recovery codes are in the audit log and emailed to the owner. So are 10 wrong codes after a correct password.

To replace the key, put a new one first in the list and keep the old one after it. Secrets are not re-encrypted, so removing the old
key makes people with older apps use a recovery code or a reset.

## Who may do what

Everyone with an account is a customer. A developer profile adds the developer role, and an administrator can add one staff
role. Being staff gives no rights beyond this table.

| Action | Customer | Developer | Moderator | Administrator |
| --- | --- | --- | --- | --- |
| Own account, notifications, reports, privacy requests | Yes | Yes | Yes | Yes |
| Someone else's account | No | No | No | Only the actions below |
| Developer profile | Can create one | Own | Own | Own |
| Projects | No | Own, and those they [work on](projects.md) | Same, with a profile | Same, with a profile |
| Moderation cases and appeals, never about themselves | No | No | Yes | Yes |
| Suspend a person, never themselves | No | No | No | Yes |
| Roles, developer verification and lost second factors, never their own | No | No | No | Yes |
| Audit log, legal holds | No | No | No | Yes |

| Caller | May use |
| --- | --- |
| AI service key | Nothing yet |
| Artifact service key | GitHub tokens of active accounts, and project access checks together with the person's own token |

| Status | Can do |
| --- | --- |
| Suspended | Every session ends. After signing in again: read their own account, appeal, use privacy rights, change password, email or second factor, unlink GitHub, delete the account |
| Deactivated | Nothing, until they reactivate. An administrator can suspend the account but not open it |
| Deletion requested | Nothing. It cannot be undone |

Roles, status, password, email, second factor and GitHub changes are in the audit log, without addresses or secrets.

## Suspension by a moderation decision

Person 4's module records the decision and Person 1's consumer in the worker carries it out. In one transaction it changes the status,
ends every session, writes the audit entry in the name of the administrator who decided, and creates the notice. If a step fails, none of
it happened.

`GET /admin/moderation/decisions/{decision_id}/enforcement` shows administrators how far it is:

| State | Meaning |
| --- | --- |
| `pending` | Decided, not carried out yet or being retried. The person still has access and has been told nothing |
| `failed` | Given up after 10 attempts, or refused. The person still has access and has been told nothing |
| `completed` | The account changed and the person was told |
| `not_applied` | The account was already closed for good |

- The event alone is not trusted. The decision must be recorded for the same person, and whoever decided must still be an active administrator.
  Otherwise the delivery goes straight to the dead letters.
- Copies of an event change nothing more.
- An overturned appeal restores the earlier status, unless another decision or an administrator keeps the account suspended.
- **After `failed`:** the alert on dead deliveries fires. Follow [dead deliveries](../runbooks/queue-backlog.md#dead-deliveries), with consumer
  `core`. If it is urgent, suspend the person with `PUT /admin/users/{user_id}/status`.

## Examples

```http
POST /api/v1/auth/register
{"email": "asha@example.com", "password": "a long passphrase"}

202 null                                    the same for a new and a known address
```

```http
POST /api/v1/auth/verify-email
{"token": "<from the link>", "password": "a long passphrase"}

200 {"access_token": "<token>", "token_type": "bearer", "expires_in": 604800, "device_token": "<token>"}
```

```http
POST /api/v1/auth/login
{"email": "asha@example.com", "password": "wrong"}

401 {"code": "login_failed", "status": 401, "detail": "...", "correlation_id": "..."}
```

```http
POST /api/v1/auth/login
{"email": "asha@example.com", "password": "a long passphrase", "device_token": "<from the last sign-in, if any>"}

200 {"mfa_required": true, "challenge": "<token>", "expires_in": 300}     only with two-factor sign-in

POST /api/v1/auth/mfa
{"challenge": "<token>", "code": "123456"}

200 {"access_token": "<token>", "token_type": "bearer", "expires_in": 604800, "device_token": "<token>"}
```

Other codes: `account_deactivated` (403, only after the correct password), `account_suspended` (403), `wrong_password` (403),
`invalid_token` (400), `password_compromised` (422), `wrong_code` (403, the challenge stays valid), `code_required` (403),
`account_not_ready` (409, a role without a second factor), `role_blocks_mfa` (409), `too_many_attempts` (429).

The website needs these pages: `/verify-email`, `/reset-password` and `/change-email`, which read `#token=`, plus
`/forgot-password` and `/github/callback`.

## GitHub linking

GitHub is linked to an account and never used to sign in, so controlling a GitHub account gives no access here.

1. Create an [OAuth app](https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/authorizing-oauth-apps) with the
   callback URL `PUBLIC_BASE_URL` + `/github/callback`.
2. Set `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET` and `TOKEN_ENCRYPTION_KEY`.

It uses a single-use state tied to the signed-in person, PKCE, and no scope, which means public information only. The token
is encrypted in the database. Unlinking, and deleting the account, also withdraw the access at GitHub. If GitHub is down at
that moment, a warning is logged and the person can remove the access in their GitHub settings.

Person 3 imports repositories. This module only hands the token of an active account to the artifact service. That key can
ask for any linked person's token, so it must be stored like a password.

## Email

Any SMTP provider with STARTTLS works: `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `EMAIL_FROM`. The server's
certificate is checked. Set up SPF, DKIM and DMARC for the sending domain. Account emails are tried once, after the
response; a failure is logged and the person asks for another. Locally, without `SMTP_HOST`, they are printed.

## Closing an account

- **Deactivate** hides the developer profile and ends all sessions.
- **Delete** also erases personal data, after every module has finished its part and unless a legal hold applies. The audit log
  stays, linked to an empty account. Projects are [closed, not deleted](projects.md), and the owner has to confirm that when others work
  on them.

When orders are added, both must be refused while a subscription renews, and deletion while money is owed to the person.

## Audit of the first version

| Severity | Finding | Now |
| --- | --- | --- |
| High | The mail client accepted any certificate, so reset links could be intercepted | Certificate checked |
| High | A stranger could sign up with someone's address and keep the password after the owner confirmed it | Password needed to confirm |
| High | No limit on sign-ins, sign-ups or emails, except the lock on one account | Limits above |
| Medium | Sign-up revealed which addresses have an account | Same answer |
| Medium | A stolen session could guess the password without limit | Limited |
| Medium | GitHub linking had no PKCE or fixed callback, and unlinking left the access open at GitHub | Added |
| Medium | A suspended person could still edit their public profile | Refused |
| Medium | No CORS rules, so the website could not call the API | Added |
| Medium | Password, email and GitHub changes were not audited; there was no way to change an email or to pause an account | Added |
| Low | Staff sessions lasted 7 days; an account without a confirmed email could be made staff | Fixed |
| Low | Spaces around a password were ignored; token responses could be cached; a reset and a password change at the same moment could block each other | Fixed |

## Remaining risks

- One-time codes can be phished: a fake site can pass on a code within 30 seconds. Passkeys would prevent that.
- Someone with a stolen password can turn on two-factor sign-in on an account without it. The owner is told by email and needs
  an administrator to undo it.
- An owner without a known device has to reset the password while an attack on the account goes on.
- A person can receive up to 10 unwanted emails an hour from a stranger.
- While Have I Been Pwned is down, breached passwords are accepted and not checked again later.
- A suspended person can delete their account and sign up again. See the proposal below.
- A decision to suspend needs a running worker. Until it runs, or if it fails, the person keeps their access.
- The 30 days for an appeal start with the decision, not when it is carried out.
- A person whom an administrator suspends directly gets no email. They learn of it when they sign in.
- `/docs` is public. It shows routes, not data.

## Suspended people who sign up again: proposal

**Not built. It keeps data after a deletion, so the founders must approve it, with qualified counsel.**

Today a suspended person may delete their account. The suspension stays in the audit log without their address. The address is
free again once the deletion finishes. A legal hold stops the deletion, and the address stays taken during it.

| Question | Proposal |
| --- | --- |
| What to keep | Only a keyed hash of the email address, the reason code and an end date. No name, IP address or device details |
| When | Only if the account was suspended when it was deleted, and only for fraud, malware or serious abuse |
| How long | 12 months, then deleted automatically |
| Effect | The new account needs a moderator's review before it can publish or sell. It is not refused, because the hash cannot show whether the suspension was fair |
| Rights | Say so in the privacy notice and when deleting. The person can appeal |
| Limits | Another address gets around it. That is accepted: the alternative is tracking devices or identities |

Until then: place a legal hold on serious cases before the person deletes the account.

## Needs a decision from the founders or counsel

- The proposal above.
- How long the audit log and emptied accounts are kept.
