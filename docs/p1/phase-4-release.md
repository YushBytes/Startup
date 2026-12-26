# Phase 4: what it adds, and what is still needed before release

Everything was tested on one computer only, with stand-ins for Persons 2 and 3. **All blockers in the [Phase 2](phase-2-release.md) and
[Phase 3](phase-3-release.md) lists still stand.** New ones:

| Needed | Who | How to verify |
| --- | --- | --- |
| Agreement on file reports | Persons 1 and 3 | Their service reports a real scan, and a failed one blocks the publication |
| Agreement on suggestions | Persons 1 and 2 | A real run is accepted, edited and refused. A prompt inside a description changes nothing |
| Review by Person 4 | Person 4 | They approve that project decisions are announced only when carried out, and the search fields |
| What may be sold and shown | Founders, with counsel | Written rules for reviewers, the list of categories, and what a rejection means |
| Reviewers | Founders | At least two people, so that nobody reviews their own work, and a target time for reviews |
| Types without a file | Founders and Person 3 | They confirm the default list. A hosted service is reviewed by eye only |
| Website | Frontend owner | Descriptions are cleaned before they are shown as HTML, and "verified" and "passed" are worded as in [publishing](publishing.md) |

## Migration

`0011_publishing` follows `0010_keep_projects`. It adds columns to `projects` and six tables: `artifact_reports`, `submissions`,
`project_restrictions`, `analysis_runs`, `proposals` and `clarification_questions`. Existing projects become drafts with the address
`p-<id>`, which the owner can change before the first publication. Closed ones become `archived`. Going back deletes the new columns and
tables with their data.

Update the API and the worker together. An old worker does not carry out decisions about projects.

## API changes for existing clients

- `PATCH /projects/{project_id}` takes any of the project's fields, no longer only `title`.
- `ProjectView` has more fields.
- The enforcement answer has `target_type`, `target_id`, `action` and `target_status` in place of `user_id` and `account_status`, and the steps
  are `apply` and `reverse`.

## Changes to Person 4's files

- `platform_ops/notifications.py`: decisions about projects are announced when they are carried out.
- `tests/integration/test_notifications.py`: one test uses a review in place of a project.
- `docs/data-inventory.md`, `docs/contracts/core-platform.md` and `docs/p4/needed-from-others.md`.
