# Access, refunds and payouts

Status: complete and tested here with a **test double** for the payment provider and a stand-in for Person 3. No real refund,
dispute, payout or download has been made. The download contract is **proposed** to Person 3.

## Who may download what

A paid order item gives one entitlement, in the same transaction that marks the order as paid. It covers:

- the version that was bought, always;
- newer versions published before `updates_until`. `update_months` of the offer sets it: `0` none, `null` all.

Older versions are not included. `GET /me/entitlements` lists what a person has.

| Who | May get | Not |
| --- | --- | --- |
| Buyer | What the entitlement covers, also when the version is withdrawn, the project archived or the seller gone | While a moderation decision holds the project or version, or a dispute is open |
| Project team | All versions of their project | |
| Moderators and administrators | Versions that were sent for review. Each time is in the audit log as `file.opened` | Drafts |

**Nobody gets a file without a passed scan.** A buyer whose account is suspended gets nothing until it is active again.

## For Person 3: before every download

`POST /internal/downloads` with your `X-Service-Key` **and the person's own bearer token**:

```json
{"release_id": "6f0c…"}
```

```json
{
  "allowed": true, "reason": "entitled", "download_id": "…", "project_id": "…",
  "artifact_id": "…", "sha256": "…", "expires_at": "2026-12-27T10:05:00Z"
}
```

1. Send the file only when `allowed` is true, only to this person, and only this `artifact_id`.
2. Compare the file with `sha256` first. If it differs, send nothing and raise an alarm.
3. A link you make must stop working at `expires_at`, five minutes later. Never store or share the answer.
4. Publish `artifact.downloaded` when the file was sent.
5. Without an answer from us, send nothing.

`reason` is `entitled`, `team` or `staff`, or why not: `not_entitled`, `disputed`, `suspended`, `not_scanned`. A person can ask 120
times an hour.

## Refunds

1. The buyer asks with `POST /orders/{id}/refunds` and a reason, for everything or for chosen items. Or an administrator starts one
   with `POST /admin/orders/{id}/refunds`.
2. An administrator who is neither the buyer nor the seller decides, and can lower the amount. `GET /admin/refunds` shows how often the
   buyer already got the files.
3. We ask the provider. `approved` is a promise.
4. When the provider confirms, the refund is `completed`: the ledger takes back the sale and our commission in proportion.

| Refund | Access |
| --- | --- |
| All of an item | Ends. The buyer can buy it again |
| Part of an item | Stays |

**A refund does not delete copies that people already have.** Only the licence terms can deal with those.

`failed` means that the provider could not pay it. Look at `GET /admin/refunds?status=failed` and start a new one. A refund made in the
provider's own dashboard is recorded, too. It names no item, so it is spread over the items by size.

Nothing decides automatically who deserves a refund. **The founders have to write that rule.**

## Disputes

When a buyer asks their bank for the money, downloads of that order pause. Won: they continue. Lost: the money is gone, so access
ends as after a refund. Send evidence at the provider; `GET /admin/disputes` lists open ones.

## Payouts

`GET /admin/balances` shows what is owed. After a transfer was made at the provider, write it down with `POST /admin/payouts`: the exact
amount owed and the provider's reference. This moves no money. If a sale or refund came in between, the answer is `balance_changed`:
look again.

A refund after a payout makes the balance negative, and later sales make up for it. **What happens when no sales follow is undecided.**
Wait with payouts until refunds are unlikely; the founders have to choose how long.

## Late and lost messages

A refund or dispute that arrives before its payment gets `409`, so that the provider sends it again. The worker asks about open orders and
approved refunds every five minutes, and once a day about orders of the last 180 days.
