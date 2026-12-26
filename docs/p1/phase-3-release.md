# Phase 3: what it adds, and what is still needed before release

Everything was tested on one computer only. **All blockers in the [Phase 2 list](phase-2-release.md) still stand.** New ones:

| Needed | Who | How to verify |
| --- | --- | --- |
| Review by Person 4 | Person 4 | They approve the two events, the invitation notice and the two audit actions |
| Agreement with Person 3 | Persons 1 and 3 | An upload by a viewer, and by someone just removed, is refused |
| Agreement with Person 2 | Persons 1 and 2 | They use `project_id` and `owner_id` as keys |
| Verification procedure | Founders | Who checks, what counts as proof, and how the website words the badge. It must not suggest an identity check |
| Website | Frontend owner | Pages for the profile, projects, teams and `/invitations`. Links from people are marked and escaped |

## Migration

`0009_projects` follows `0008_suspensions`. It adds `projects`, `project_collaborators` and `project_invitations`, three columns to
`developer_profiles` and one to `developer_verifications`. Nothing existing is changed or removed. Going back deletes the new tables and
columns with their data.

A verification from before this migration has no checked link, so it is not shown until an administrator checks again.

## API changes for existing clients

- `GET /developers/{username}` has `verified` in place of `verification` and `is_public`.
- A verification needs `claim`, and `method` is one of three values.
- Profile links must be `https`.

## Changes to Person 4's files

- `event_contracts/payloads.py`, `catalogue.py` and `docs/contracts/events.md`: two events, marked proposed.
- `platform_ops/notifications.py`: the invitation notice.
- `platform_ops/audit.py`: `developer.verification_changed` and `project.team_changed`.
- `docs/data-inventory.md` and `docs/contracts/core-platform.md`.
