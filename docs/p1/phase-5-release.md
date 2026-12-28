# Phase 5: what it adds, and what is still needed before release

Everything was tested on one computer only, with a stand-in for Person 3. **All blockers in the [Phase 2](phase-2-release.md),
[Phase 3](phase-3-release.md) and [Phase 4](phase-4-release.md) lists still stand.** New ones:

| Needed | Who | How to verify |
| --- | --- | --- |
| Files stay as long as a version names them | Person 3 | They agree, and their deletion job asks first |
| Licence list and flags | Founders, with counsel | Written approval of the list, the flags and what reviewers must check |
| Hosted offers | Founders and all four | A decision on how access works. Until then `HOSTED_OFFERS` stays off |
| Review by Person 4 | Person 4 | They approve the audit action and the notices about versions |
| Website | Frontend owner | It shows a declared system as not tested, and the full custom terms before a purchase |

## Migration

`0012_releases` follows `0011_publishing`. It adds `releases` and `offers`, four columns to `submissions` and one to `project_restrictions`.
Nothing existing changes. A project that was published before has no version: its page still shows its file, and the next submission can add
one. Going back deletes versions, offers and moderation effects on versions.

Update the API and the worker together.

## API changes for existing clients

- A submission has `release_id` and `offer_ids` in place of `artifact_id`.
- A decision has `flags_accepted`.
- `GET /catalogue/{slug}` has `releases` and `offers`.

## Changes to Person 4's files

- `platform_ops/audit.py`: `release.changed`.
- `platform_ops/notifications.py`: decisions about versions are announced when they are carried out.
- `docs/data-inventory.md`, `docs/contracts/core-platform.md`.
