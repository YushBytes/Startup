# Threat model of Person 1's part

What someone could try, what stops them, and which test shows it. Reviewed by the AI agent that wrote the code. **An independent review
by a person is still needed before launch.** Sign-in and accounts are in [accounts and access](security.md).

| Someone tries to | What stops it | Test |
| --- | --- | --- |
| Read or change something by guessing or knowing its ID | One permission check per kind of object; outsiders get 404 | `test_core_ownership.py` tries every route with an ID |
| Call a restricted route without the right | Roles and service keys are declared on each route | `test_every_restricted_route_refuses_everyone_else` |
| Pay less, or in another currency | Prices come from the database. The confirmed amount must match exactly | `test_money_that_does_not_fit_is_kept_for_a_person` |
| Fake a payment message | Signature over the raw body, compared in constant time | `test_webhooks_must_be_signed` |
| Repeat a payment or refund message | Each message and payment counts once, also in parallel | `test_a_message_counts_once`, `test_a_refund_ends_access_when_the_provider_confirms` |
| Say in the browser that they paid | Nothing reads it. Only the provider's word counts | `test_an_order_is_paid_only_when_the_provider_says_so` |
| Buy the same thing twice, or be charged twice | One open order per offer and buyer. A second charge goes to a person | `test_requests_can_be_repeated_but_not_changed`, `test_paying_an_old_order_after_buying_with_a_new_one` |
| Download without buying, or another version | Access is checked for each download | `test_only_a_confirmed_payment_gives_access`, `test_the_update_period_decides_about_newer_versions` |
| Keep downloading after a refund | Access ends in the same transaction. Copies already made stay | `test_a_refund_and_a_download_at_the_same_time` |
| Get malware to buyers | No version is sold or sent without a passed scan. A later failed scan stops both | `test_buyers_keep_access_unless_the_file_or_project_turns_dangerous` |
| Change a version after the review | Published versions and active offers are fixed | `test_core_releases.py` |
| Review, refund or pay out to themselves | Staff cannot decide about their own projects, purchases or sales | `test_who_can_decide_about_a_refund`, `test_core_publishing.py` |
| Rewrite what was sold or owed | The database refuses changes to order items and ledger entries | `test_later_changes_do_not_reach_an_order` |
| Inject SQL | Queries are parameterised; a linter rule stops string-built SQL | `ruff` rule S608 |
| Inject instructions into the AI | AI text is only a suggestion. A developer accepts it, and it cannot change a status, price or right | `test_core_publishing.py`. What the AI itself does with project text is Person 2's part |
| Flood the API | Limits per person for orders and downloads, per network for sign-in. Queries end after 20 seconds | `test_downloads_are_limited`, `test_a_stuck_request_gives_up` |
| Run the payment test double in production | Shared environments refuse to start with it | `test_production_refuses_unsafe_settings` |

## What stays open

| Risk | Level | Owner |
| --- | --- | --- |
| No real provider, so its signatures, retries and dashboard refunds are untested | High for paid sales | Person 1, after the founders' choice |
| A buyer can download and then ask for a refund. The administrator sees the downloads; nothing prevents it | Medium | Founders: refund rules |
| The database owner can disable the triggers and change records. With the [second role](../deployment.md#two-database-roles), the API and worker cannot | Medium | Person 4: set up the role in staging and production |
| `/api/v1/internal/` and `/metrics` depend on the proxy to stay private, and the service keys are the second barrier for `/internal` | Medium | Person 4 |
| The API does not limit the size of requests, except for payment messages. The proxy must | Medium | Person 4 |
| Webhooks have no limit per address, only a size limit and a signature | Low | Person 4: limit at the proxy |
| Administrators can reach money and people alone. Everything is audited, nothing needs two people | Medium | Founders |
