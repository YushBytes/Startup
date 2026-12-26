# Phase 7: what it adds, and what is still needed before release

Access, refunds, disputes and payout records were tested on one computer with real PostgreSQL, a **test double** for the provider and a
stand-in for Person 3. **No real refund or download was made.** All blockers in the [Phase 2](phase-2-release.md),
[Phase 3](phase-3-release.md), [Phase 4](phase-4-release.md), [Phase 5](phase-5-release.md) and [Phase 6](phase-6-release.md) lists still stand.
New ones:

| Needed | Who | How to verify | Status |
| --- | --- | --- | --- |
| Agreement on `/internal/downloads` | Person 3 | They approve the [five rules](access.md#for-person-3-before-every-download) and test a refused and an expired download | Open |
| Refund rules, also after a download | Founders, with counsel | Published text | Open |
| Paused downloads during a dispute | Founders | They confirm the rule | Open |
| Waiting time before payouts, negative balances, commission on refunds | Founders, with counsel | Written rules | Open |
| Two administrators | Founders | Nobody decides about their own purchase or sale | Open |
| Refunds and disputes in the provider's sandbox | Person 1, after the contract | Full, partial, failed, disputed won and lost | Open |
| Review by Person 4 | Person 4 | They approve the audit action `file.opened` | Open |
| Website | Frontend owner | Says that a refund ends access, shows the answer to a refund request, and `updates_until` | Open |

## Migration

`0014_entitlements` follows `0013_orders`. It adds six tables, gives access to orders that were paid before, and widens three checks.
Going back **deletes all access records**, and is refused by the database once there is a refund or a payout.

Update the API and the worker together.

## Known limits

- Hosted access and subscriptions do not exist. Hosted offers cannot be ordered.
- A buyer gets no email when a refund request is declined. The order page shows the answer.
- A new price is a new offer, so someone can buy the same project again at the new price.
- Money that arrives for an account that was closed in the meantime is a payment problem for a person.
