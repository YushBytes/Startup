# Phase 3: what it adds, and what is still needed before release

Everything was tested on one computer only. **All blockers in the [Phase 2 list](phase-2-release.md) still stand.** New ones:

| Needed | Who | How to verify |
| --- | --- | --- |
| Review by Person 4 | Person 4 | They approve the two events, the invitation notice and the two audit actions |
| Agreement with Person 3 | Persons 1 and 3 | An upload by a viewer, and by someone just removed, is refused |
| Agreement with Person 2 | Persons 1 and 2 | They use `project_id` and `owner_id` as keys |
| Closed projects and usernames | Founders, with counsel | They answer the two tables in [projects](projects.md) on closed projects and given-up usernames |
| Verification procedure | Founders | Who checks, what counts as proof, and how the website words the badge. It must not suggest an identity check |
| Website | Frontend owner | Pages for the profile, projects, teams and `/invitations`. Links from people are marked and escaped |

## Migration

`0009_projects` follows `0008_suspensions`. It adds `projects`, `project_collaborators` and `project_invitations`, three columns to
`developer_profiles` and one to `developer_verifications`. Nothing existing is changed or removed. Going back deletes the new tables and
columns with their data.

A verification from before this migration has no checked link, so it is not shown until an administrator checks again.

`0010_keep_projects` adds `projects.closed_at` and makes the database refuse to delete a project that has a team or open invitations. It
keeps all existing rows. Going back drops `closed_at`; closed projects stay read-only, because their owner's account is gone.

Update the API and the worker together: an old worker would still try to delete projects.

## API changes for existing clients

- `POST /me/delete` answers 409 `shared_projects` when others work on the person's projects. Repeat it with `close_shared_projects: true`.
- Changing a closed project gives 409 `project_closed`. Projects have `closed_at`.
- `GET /developers/{username}` has `verified` in place of `verification` and `is_public`.
- A verification needs `claim`, and `method` is one of three values.
- Profile links must be `https`.

## Changes to Person 4's files

- `event_contracts/payloads.py`, `catalogue.py` and `docs/contracts/events.md`: two events, marked proposed.
- `platform_ops/notifications.py`: the invitation notice.
- `platform_ops/audit.py`: `developer.verification_changed` and `project.team_changed`.
- `docs/data-inventory.md` and `docs/contracts/core-platform.md`.
