# Developers, projects and teams

Status: **proposed**. Written for Phase 3 and tested locally. Routes are in the [HTTP contract](../contracts/core-http.md), sign-in and
staff roles in [accounts and access](security.md).

## Developer profile

`PUT /me/developer-profile` creates or replaces the caller's own profile. It needs a confirmed email.

| Field | Rule |
| --- | --- |
| `username` | 3 to 39 of `a-z`, `0-9` and `-`, unique. Capitals become small letters. Names such as `admin` and `support` are reserved |
| `display_name`, `headline` | One line, up to 80 and 120 characters |
| `bio` | Up to 2000 characters |
| `portfolio_url`, `links` | `https` links to a named website, without a port or sign-in details. Up to 10 `links` |
| `social_links` | `github`, `gitlab`, `linkedin`, `x`, `youtube`. Each must lead to that site |
| `is_public` | `false` hides the profile |

Invisible characters that can reverse or hide text are refused. The API never opens the links. The website must escape all text and add
`rel="nofollow ugc noopener"` to the links.

`GET /developers/{username}` is for everyone. It never has the email, account status, linked GitHub account or anything about sign-in.
Hidden, suspended, deactivated and deleted developers all give the same 404.

## Verified means one checked link

**This is not an identity check or KYC.** It says that an administrator saw proof that the developer controls one link on the profile.
Everything else on the profile is the developer's own claim.

- An administrator, with a second factor and never for themselves, sends `result`, `method` (`domain`, `code_host` or `portfolio`), the
  `claim` (the link) and `evidence` (where the proof can be seen). Never put identity documents there.
- Every decision is kept with who decided and when. Only administrators see it: `GET /admin/developers/{user_id}/verifications`.
- Visitors see the method, the link and the date, or nothing. A rejected or withdrawn verification looks like none.
- Send `unverified` to take a verification back.
- It ends by itself when the developer changes their username or display name, or removes the checked link.
- All changes are in the audit log, without the evidence.

## Projects

A project has a permanent `project_id`, one owner and a title. Descriptions, categories, public pages and publishing come with Phase 4, in
the same table. The owner is set when the project is created, and no route changes it.

### Who may do what

| Action | Owner | Editor | Viewer | Anyone else, staff too |
| --- | --- | --- | --- | --- |
| See the project and its team | Yes | Yes | Yes | No (404) |
| Change the project | Yes | Yes | No | No (404) |
| Upload files and import repositories (Person 3) | Yes | Yes | No | No (404) |
| Invite, see and withdraw invitations | Yes | No | No | No (404) |
| Change a role, remove someone | Yes | No | No | No (404) |
| Leave | No | Yes | Yes | - |
| Publish, sell (Phase 4 and later) | Yes | No | No | No |

Only the owner manages the team, so no collaborator can give rights to anyone. `projects.load` is the only permission check, and every
service function uses it. Each request reads the role again, and each change locks the project first, so a removal applies at once.

### Invitations

- Only active developers can be invited, by username. The owner chooses the role.
- The invited person sees the title, the owner and the role. The project stays closed until they accept.
- An invitation works once and for 14 days. Accepting, declining or withdrawing deletes it. One person can have one per project.
- One developer can send 50 a day, so that invitations cannot be used to pester people.

### When an account closes

| Account | Effect |
| --- | --- |
| Owner suspended or deactivated | The project becomes read-only for everyone, and open invitations stop working. Collaborators can still look and leave. It is undone when the account is active again |
| Owner deleted | See below |
| Collaborator suspended or deactivated | No access until the account is active again. The membership stays |
| Collaborator deleted | Memberships and invitations are deleted. The project goes on |

### When the owner's account is deleted

**No project is ever deleted**, and the database refuses to delete one that has a team. Releases, purchases and licences will point to
`project_id`, so it must stay valid.

1. **Asking.** If others work on the owner's projects, `POST /me/delete` answers 409 `shared_projects`. The website explains that these
   projects close for good and repeats the request with `close_shared_projects: true`. The owner can also remove the others first. This
   informs the owner. It never stops them from deleting the account.
2. **At once.** The owner is signed out and nobody can change the projects. Their open invitations stop working.
3. **When every module has erased its part.** The projects get `closed_at`. Invitations are deleted. The team can still look and leave.
4. **The title** stays only while someone still works on the project. After that it becomes `Deleted project`.

What remains is the project ID, its dates, and the ID of an emptied account. No name or email. Nobody becomes the owner automatically:
a collaborator never agreed to that, and it would hand over a developer's work and later their customers. A legal hold stops step 3.

Project changes lock the project first and then the accounts involved. So a deletion waits for a change that is under way, and every later
change is refused.

**Needs approval from the founders** (what is built is the cautious default):

| Question | Built now | Proposal |
| --- | --- | --- |
| How long may a team keep a closed project? | Until the last person leaves | 12 months, with a notice before |
| Should the team hear about it? | They see it in the project | A notice when the owner asks for the deletion. It needs a change by Person 4 |
| May someone take over? | No | Only through an ownership transfer, below, before the deletion |
| What about projects with customers? | Nothing can be sold yet | Phase 4 and later: customers keep what they bought, and sales stop. With counsel: what the owner still owes |
| How long do the empty project rows stay? | For good, without personal details | The same as the emptied accounts |

### Changing the owner: not built

The product requirements do not mention it. Until they do, an owner who deletes the account closes the projects for good. If the
founders want it, it needs at least:

1. The new owner is an active developer and already a collaborator, and accepts.
2. The old owner confirms with their password, and their second factor if they have one.
3. Both changes happen in one transaction, with an audit entry, an event and a notice to both.
4. Decisions on money owed, running subscriptions, licences and a verified developer badge. These need the later phases.

## For the other modules (proposed)

| Who | What |
| --- | --- |
| Person 2 | `project.created` carries `project_id` and `owner_id`. Both are permanent. Use them as keys, and never usernames or titles. The AI key opens no route yet |
| Person 3 | Before every upload or import: `POST /internal/projects/{project_id}/access` with the service key **and** the person's token. Go ahead only when `can_edit` is true. Do not keep the answer |
| Person 4 | New events `project.invitation_created` and `project.membership_changed`, a notice for the invited person, and two audit actions |

**Reports about projects are not possible yet.** `owner_of` answers only for people. Otherwise a decision to suspend a project would be
announced without being carried out. Phase 4 adds both together.

## Known limits

- A username that someone gives up can be taken by someone else at once. See the proposal below.
- Deleting an account does not send `project.membership_changed`. Modules learn of it from `user.deletion_requested`.
- A developer cannot delete a single project.
- The owner is not told when an invitation is accepted or declined. They see it in the team list.

## Usernames that are given up: proposal

**Not built. The product requirements only ask for unique usernames, and a reservation keeps data, so the founders must decide.**

The risk: a developer changes `asha` to `asha-dev`, or deletes the account, and a stranger takes `asha`. Old links, bookmarks and mentions
then lead to the stranger. The owner of a project could also invite the stranger by mistake.

What already limits it, and is tested:

- The new holder gets only the name. The badge, projects, invitations and profile text stay with the first person.
- A verification ends when the username changes, so a badge cannot travel either way.
- All modules use `user_id` and `project_id`, never usernames.
- `deleted-<id>`, the name of an emptied account, is too long for anyone to choose. A name is not free while a deletion is under way.
- Names such as `admin` and `support` are reserved.

| Question | Proposal |
| --- | --- |
| After a change of username | Keep the old name for the same account for 90 days. Only they can take it back. The old link gives 404, and no redirect |
| How often may a username change? | Once in 30 days, so that nobody collects names |
| After an account is deleted | Keep only a keyed hash of the name for 90 days, then delete it. The first person cannot reclaim it either |
| Verified, or later with customers | 12 months instead of 90 days |
| Trademarks and impersonation | A report to moderators. Never by who asks first |
| Rights | Say so in the privacy notice. Counsel confirms that the hash is acceptable after a deletion |

Until then, the website should warn before a change that the old name becomes free at once, and show the display name and verified link
when someone is invited.
