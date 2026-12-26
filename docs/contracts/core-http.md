# Core HTTP contract

Status: **proposed by Person 1, awaiting review by Persons 2, 3 and 4.** Nothing here is implemented yet.
Person 4's routes are in [http.md](http.md) and run in the same process.

## Conventions

- People send `Authorization: Bearer <access_token>`. A session lasts 7 days.
- Modules send `X-Service-Key`. The AI service and the artifact service have different keys, and each opens only its own routes.
- Errors are `application/problem+json` with a stable `code`.
- Money is an integer in minor units, with a currency.
- `POST /orders` needs an `Idempotency-Key` header. Repeating a request with the same key returns the same order.
- Keep `/api/v1/internal/` off the internet.

## Person 2: AI

1. Read `GET /internal/projects/{project_id}`: current fields, releases, and the developer's answers.
2. Send `POST /internal/projects/{project_id}/analysis` with a `run_id`, the model and prompt versions in `source`, one
   proposal per field with `confidence` and `evidence`, and any questions. Repeating a `run_id` changes nothing.
3. Publish your `analysis.completed` event.

Values are checked against the same rules as a developer's own input, so an unknown category is refused with
`invalid_value`. A new run replaces proposals that nobody has decided yet. The developer accepts, corrects or rejects each
one, and cannot submit while any is open or a `required` question is unanswered.

## Person 3: artifacts

1. Before an upload or a download, call `POST /internal/access-check` with your service key **and the person's own bearer
   token**. Go ahead only when `allowed` is true. For a download, serve exactly the returned `artifact_id` and compare
   `sha256`. Ask every time: a refund or a failed scan ends access at once.
2. After each step, send `PUT /internal/releases/{release_id}/technical-result` with **everything known so far**, because it
   replaces the previous report. `evidence` is shown to customers, so keep it to summaries.
3. The file of a submitted or published release cannot change (`artifact_fixed`). Reporting a new scan of the same file is
   allowed, and a scan that no longer passes blocks downloads.
4. `GET /internal/users/{user_id}/github-token` returns a linked developer's token. It reads **public** repositories only:
   GitHub's scope for private ones also grants write access, so private import needs a GitHub App. We decide that together.

## Developers of hosted apps

A customer arrives at `hosted_url` with `?launch_code=`. The app's server sends it to `POST /hosted/redeem` with its
`project_id`, within 2 minutes and once. The answer has a stable `entitlement_id` to use as the customer's ID, and
`valid_until`. Ask the customer to launch again when that date has passed.
