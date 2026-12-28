# Catalogue, review and publishing

Status: **proposed**. Written for Phase 4 and tested locally. Routes are in the [HTTP contract](../contracts/core-http.md), teams and
roles in [projects](projects.md).

## What is shown to whom

`GET /catalogue` lists projects that are `published`, `public` and belong to an active developer. `GET /catalogue/{slug}` also opens
`unlisted` ones. Everything else gives the same 404: drafts, suspended and archived projects, and projects of suspended, deactivated or
deleted developers. Filters are `category`, `project_type`, `tag`, `platform` and `developer`; `sort` is `newest`, `updated` or `title`.
Unknown filters are refused. A page has at most 100 entries.

The catalogue and the search index show **only reviewed text**. A visitor cannot see that an update is being prepared.

## From draft to published

| Status | Meaning | Next |
| --- | --- | --- |
| `draft` | Only the team sees it | The owner submits it |
| `submitted` | Waits for a moderator. Nobody can edit it | A moderator starts the review, or the owner withdraws it (`draft`) |
| `under_review` | One moderator reads it | `approved`, `changes_requested` or `rejected` |
| `changes_requested` | The team changes it | The owner submits it again |
| `approved` | May go live, but is not live | The owner publishes or withdraws it |
| `published` | Everyone sees it | Updates, `archived`, `suspended` |
| `rejected` | Final | `archived`; restoring leads back to `rejected` |
| `suspended` | Taken down by staff | The status from before, when the last reason is lifted |
| `archived` | Taken down by the owner | `draft`. It needs a new review |

All changes of status go through `lifecycle.set_status`, which knows the allowed steps and publishes the event in the same transaction.

**A submission is a copy.** It holds the text, the new version with its file, and the new offers ([versions and offers](releases.md)). The reviewer decides on the copy, and exactly that copy goes live.

- The owner sends the `revision` they looked at. If the text changed since, the answer is 409 `changed_meanwhile`.
- An approval belongs to one submission. After a withdrawal, a suspension or a closed account it is worth nothing.
- The file is checked at the submission, at the approval and again at the publication.
- A live project stays as it is while an update is reviewed. A rejected update changes nothing that customers see. Changes wait in
  `pending_changes`, also after a suspension or an archive, so no unreviewed text ever comes back with the project.
- Settings are not reviewed: `visibility`, `ai_allowed`, and `slug`, which is fixed once the project has been live.

### What a submission needs

A confirmed email, `title`, `summary`, `description`, `category` and `project_type`, no undecided AI suggestions, answers to required
questions, and two confirmations: the rights to distribute the work, and the truth of the page. And for the file:

| Rule | Setting | Default |
| --- | --- | --- |
| The file of a version must have passed the scan | - | Always |
| Types that need no file | `UNSCANNED_PROJECT_TYPES` | `saas`, `api`, `web_app` |
| Types whose file must pass the test build too | `BUILT_PROJECT_TYPES` | None, until Person 3's sandbox works |

`pending`, `failed`, `error` and `unsupported` all block. `unsupported` never means safe.

### Review

- Reviewers are moderators and administrators, with a second factor, and never someone on the project's team.
- The moderator who started a review decides. An administrator can take over.
- Each decision needs a reason code and what was checked (`evidence`, only for staff). The `note` is for the developer.
- The reviewer sees the text, the live text, the file's checks, which text AI wrote and on what evidence, and earlier submissions.
- Decisions are in the audit log.

## Decisions by moderation

`suspend_project` and `request_changes` are carried out by Person 1's consumer, the same way as
[suspensions of people](security.md#suspension-by-a-moderation-decision): once, only when the decision is recorded for this project by an
active member of staff, and announced only when it is true. `GET /admin/moderation/decisions/{decision_id}/enforcement` shows the state.

- Several decisions can hold a project. It returns when the last one is overturned.
- An appeal does not undo what the owner did since, such as archiving it.
- Only projects that were live at some time can be reported. For others the answer is the same as for an unknown ID.
- In an emergency an administrator uses `PUT /admin/projects/{project_id}/status`. It is audited, but the owner cannot appeal it.

## For Person 2: suggestions

The team asks with `POST /projects/{project_id}/analysis`, which publishes `analysis.requested`.

1. `GET /internal/projects/{project_id}/analysis` returns the text, its `revision`, the file checks and the developer's answers. It gives 403
   `ai_not_allowed` until the owner turns `ai_allowed` on.
2. `POST` to the same path sends one run: `run_id`, the `revision` that was read, `source` (model, prompt and schema versions), `outcome`,
   proposals and questions. Each proposal has a confidence from 0 to 1 and at least one piece of evidence.

Sending a run twice changes nothing. If the text changed meanwhile, the answer is 409 `stale_analysis`: read again. A proposal becomes
part of the project only when its owner or an editor accepts it, possibly with a correction. A newer run or an edit by a person replaces
the open proposals. AI cannot submit, approve or publish, and its results pass the same checks as text from people.

**Treat the project's text as untrusted input to the model.** Answers by the developer are statements, not evidence.

## For Person 3: results

`PUT /internal/projects/{project_id}/files/{artifact_id}` sends everything known about one file: `sha256`, `reported_at`, `scan`, `build` and
`compatibility`. Send it after the upload and after every check. An ID always means the same bytes: another checksum gives 409
`artifact_fixed`. The newest `reported_at` wins, so late and repeated reports do no harm.

- A finished check needs the tool and its time. `compatible` needs a real test; otherwise say `likely_compatible`.
- The public page shows the file's checks as they are, also when a later scan fails.
- Events carry only an ID and an outcome, so this route is the source. The five `artifact.*` events stay useful for analytics.

## For Person 4

`published_project` and `published_projects` answer from the catalogue. The index follows `project.status_changed` and `project.updated`, which are also sent when the developer's name or status changes.
Developers get the existing notices about `project.status_changed`.

## Known limits

- The numbers of a page can shift while someone publishes, because pages are counted from the start.
- An owner cannot delete a single project, only archive it.
- Images, videos and links on the page need Person 3's storage.
- After a file fails a later scan, the page stays online and shows it, but its offers disappear.
