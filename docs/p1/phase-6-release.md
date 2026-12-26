# Phase 6: what it adds, and what is still needed before release

Orders, payment messages, reconciliation and the seller ledger were tested on one computer, against real PostgreSQL and a **test
double** for the provider. **No sandbox or real payment was made. Paid sales cannot be released yet.** All blockers in the
[Phase 2](phase-2-release.md), [Phase 3](phase-3-release.md), [Phase 4](phase-4-release.md) and [Phase 5](phase-5-release.md) lists still
stand. New ones:

| Needed | Who | How to verify | Status |
| --- | --- | --- | --- |
| Provider, launch countries, currencies | Founders | Signed contract with marketplace payouts | Open |
| Commission | Founders | `COMMISSION_BPS` set; published to sellers | Open |
| Tax, invoices, seller onboarding, payout dates | Founders, with counsel and an accountant | Written rules | Open |
| Provider adapter | Person 1, after the contract | The sandbox list in [orders](orders.md#choosing-a-provider) | Open |
| Someone who works through payment problems | Founders | A named person and a daily check | Open |
| Alert for `payment needs attention` and for a failing `payments` task | Person 4 | A test alert reaches a person | Open |
| Review by Person 4 | Person 4 | They approve `tasks()` on the core adapter and the use of `order.paid` | Open |
| Website | Frontend owner | Shows the full terms before the purchase, repeats with the same key, and trusts only `GET /orders/{id}` | Open |

## Migration

`0013_orders` follows `0012_releases` and only adds tables: `orders`, `order_items`, `payment_events`, `seller_ledger`. Going back
**deletes every order and payment record**. After the first real order, never go back past it: deploy a fix instead.

Update the API and the worker together.

## Changes to Person 4's files

- `platform_ops/cli.py`: the worker also runs `tasks()` of the core adapter, if it has any.
- `docs/data-inventory.md`, `docs/runbooks/provider-outage.md`.

## Known limits

- One order cannot hold offers in different currencies.
- A seller who closes their account keeps what they are owed in the ledger, but how it is paid is undecided.
- Refunds, disputes and access come in Phase 7.
