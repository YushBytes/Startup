# Phase 9: is it ready to launch?

| Question | Answer |
| --- | --- |
| Is Person 1's part built and tested on a local computer? | **Yes** |
| Does it work together with Persons 2 and 3? | **Not known.** Their services do not exist here. Stand-ins used the proposed interfaces |
| Has it run in staging? | **No.** There is no host yet |
| Can it go to production? | **No**, see the blockers |

## What was checked on the container image

`uv run python -m tests.walkthrough IMAGE --previous OLDER_IMAGE` runs the real image with its own database, API and worker, on a
read-only disk, without privileges and with a database role that cannot change tables. Over HTTP, five people then:

1. sign up, confirm by email, and use two-factor sign-in as staff;
2. publish a reviewed version with an offer, and find it in the search;
3. order it, fail to pay, pay while the worker is dead, and get the access and the emails;
4. lose the download through a suspension, and get it back through an appeal;
5. get a refund, and delete an account.

It also restarts the database, looks for secrets in the logs, and starts the image with staging settings: with the payment test double or a
local key it refuses. At the end the image of Phase 7 runs with the new database, as in a rollback, and sells once more.

The scan of the image (`grype v0.87.0 --only-fixed --fail-on high`) found nothing high or critical. Four medium and one low in Python 3.13
are fixed only in later Python versions.

**Stand-ins, so not proven:** the mail server had no encryption or login, payments used the local test double, and the script reported the scan
in place of Person 3.

## Blockers

| Blocker | Who | Closed when |
| --- | --- | --- |
| Payment provider, countries, currencies, commission, tax and invoices, refund and payout rules | Founders | Decided in writing |
| Adapter for that provider | Person 1, after the contract | Payments, refunds, disputes and repeated messages pass in its sandbox |
| Host, domains, secrets, backups, proxy limits, alerts that reach a person | Person 4, with the founders | The checks in the [Phase 8 list](phase-8-release.md#needed) pass in staging |
| Hosted CI | Person 4 | Green on the release commit |
| Changes to Person 4's files and the shared contracts | Person 4 | They approve each list in the Phase 2 to 9 documents |
| Uploads, scans and downloads | Person 3 | Their service passes the walkthrough with a real file ([rules](access.md)) |
| Suggestions and evidence | Person 2 | Their service sends real ones ([contract](../contracts/core-http.md)) |
| Real email provider, and a GitHub app if linking is wanted | Founders | An email arrives, and an account links, in staging |
| Terms, privacy, data retention, licence texts, takedown process | Founders with counsel | Approved |
| At least two administrators and two reviewers, and a person who works through payment problems daily | Founders | Named |
| Independent security review | Founders | No open critical or high finding |
| Screens for all of this | Frontend | The walkthrough works in a browser |

Free projects could launch earlier than sales: without a provider the API refuses paid orders. All other blockers still count.

## Changes to Person 4's files

`docs/deployment.md`: a second database role and a size limit. Suggested for CI, not added: run the walkthrough on the built image.
