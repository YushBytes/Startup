# Orders and payments

Status: the domain is complete and tested. **No real payment provider is connected, and no real or sandbox payment has ever
been made.** `PAYMENT_PROVIDER=local` is a test double: it moves no money, and staging and production refuse to start with it.
Without a provider, or without `COMMISSION_BPS`, only free offers can be ordered.

What a paid order gives, and refunds, disputes and payouts: [access](access.md).

## Buying

1. `POST /orders` with `offer_ids`, `terms_accepted: true` and an `Idempotency-Key` header (new for each order, the same when a
   request is repeated). The answer has the order and a `checkout_url`.
2. Send the buyer to `checkout_url`.
3. When they come back, ask `GET /orders/{id}` until it says `paid`. Coming back from the provider proves nothing.

```json
{"offer_ids": ["6f0c…"], "terms_accepted": true}
```

The caller never sends a price. Everything in the order is copied from the offer and the newest version whose file passed its
scan: price, currency, licence text, users, update period, version and checksum. Later changes do not reach it, and the
database refuses to change those rows.

| Code | Meaning |
| --- | --- |
| `offer_unavailable` | Not on sale, not visible, seller not active, or no version with a passed scan |
| `own_project` | The buyer is on the project's team |
| `already_bought`, `order_open` | The same offer was bought, or waits for payment in another order |
| `mixed_currencies` | One order has one currency |
| `idempotency_conflict` | The key belongs to an order for other offers |
| `payments_unavailable` | No provider or no commission is set |
| `provider_unavailable` | The provider did not answer. Repeat with the same key: it never creates a second order |

## Status

| From | To | When |
| --- | --- | --- |
| `pending` | `paid` | The provider confirmed exactly the total in the right currency. A free order is paid at once |
| `pending` | `cancelled` | The buyer cancelled |
| `pending` | `expired` | `CHECKOUT_MINUTES` passed, the checkout is closed and the provider knows of no payment |
| `paid` | `refunded` | Everything was paid back |
| `cancelled`, `expired` | `paid` | The payment was made just before. The money is there, so the order counts |

A failed attempt only sets `payment_failed_at`; the buyer can try again.

## Messages from the provider

`POST /payments/{provider}/webhook` checks the signature over the raw body first. Each message is stored once by its ID. The same
payment under another ID changes nothing. The order of arrival does not matter.

Money that does not fit an order changes no order. It appears in `GET /admin/payment-problems`, and the log has the error
`payment needs attention`:

| Outcome | What to do |
| --- | --- |
| `amount_mismatch` | Compare with the provider. Refund it there |
| `paid_twice` | A second charge for something already bought. Refund it there |
| `account_gone` | The buyer closed their account before the money came. Refund it there |
| `refund_too_large` | More went back than was paid, for example a refund and a lost dispute. Look at both there |
| `unknown_order`, `wrong_checkout`, `payment_reused` | Our records and theirs differ. Find out why before refunding |

Then `POST /admin/payment-problems/{id}/solve` with a note. It is audited, and moves no money.

## Reconciliation

Every five minutes the worker asks the provider about open orders, and once an hour about orders that ended in the last three
days. A lost webhook is found that way. An order expires only after its checkout is closed and the provider has answered. While
the provider is down, orders stay `pending`.

Every process that serves the API or runs the worker needs the same payment settings.

## What sellers are owed

`seller_ledger` gets one entry per paid item: gross, commission and net. Entries never change; corrections are new entries. The
commission is fixed when the order is placed and rounded down. `GET /me/earnings` shows the totals. **It promises no payout
date.** Tax is neither calculated nor shown.

## For Person 4

`order.paid` is written in the same transaction as the status and the ledger, exactly once per order. It is the confirmed
payment. Never act on anything earlier.

## Choosing a provider

Founders decide. These notes come from search summaries of the official documentation in December 2026, not from an account or a contract.
**Confirm each with the provider before signing:**

- [Razorpay Route](https://razorpay.com/docs/payments/route/apis) splits payments to linked accounts, can hold a transfer, and
  reverses transfers on refund. It looks like the best fit for sellers in India. Its
  [webhooks](https://razorpay.com/docs/webhooks/best-practices) are signed, repeated and unordered, which this design expects.
- [Stripe](https://support.stripe.com/questions/support-for-money-transfers-from-international-platforms-to-india-based-stripe-accounts)
  describes India as invite-only and limits transfers to Indian accounts from abroad.

Ask both: sellers outside India, buyers paying in USD and EUR, invoices and tax, who carries disputes, and what sellers must provide.

An adapter implements `PaymentProvider` in `core_api/payments.py`. Before it is used, show in the provider's sandbox:

- a changed body and a wrong secret are refused;
- asking twice for a checkout of one order never allows two payments;
- `close` really stops payment, and `history` finds payments, refunds and disputes whose webhook was lost;
- repeating a refund with the same `refund_id` pays once;
- every call to the provider has a timeout of a few seconds;
- `event_id` stays the same when a message is repeated;
- amounts are in the currency's smallest unit.

## Trying it locally

Set `PAYMENT_PROVIDER=local` and `COMMISSION_BPS=1000`, place an order, then:

```bash
uv run core-api local-payment ORDER_ID          # or --type payment.failed, refund.succeeded, dispute.opened …
```
