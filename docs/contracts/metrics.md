# Analytics contract

Status: **proposed by Person 4, awaiting review by Persons 1 and 2.**

## Sending events from the client

`POST /api/v1/analytics/events` takes up to 50 events: `impression`, `project_view`, `search_click` (with the
`search_id` the search returned), `demo_started` and `install_reported` (with an `outcome`, signed in only). The
client creates each `event_id`, so a retried request is not counted twice. Events older than 7 days are refused.

Orders, refunds, disputes, downloads, compatibility checks, releases and sign-ups come from platform events. Clients
cannot report them.

## People

- A person appears as a keyed pseudonym, never as a user ID, and only after they consent to analytics.
- Orders always carry the pseudonym, and so does publishing, because repeat buyers, refunds and active developers
  cannot be counted otherwise. **The founders need to confirm the legal basis for this.**
- Withdrawing consent removes the pseudonym from past behaviour. The events remain as anonymous counts.
- Training datasets need a second, separate consent. `platform-ops dataset-export` applies it, gives every export new
  pseudonyms, and writes a manifest with the source, purpose, checksum and deletion date.

## Daily metrics

Days are UTC. The last 8 days are recalculated every hour, because late events are accepted for 7 days. A rate has no
row on a day when its denominator is zero.

| Metric | Formula |
| --- | --- |
| `signups` | Number of signup events |
| `impressions` | Number of impression events |
| `project_views` | Number of project_view events |
| `demos` | Number of demo_started events |
| `downloads` | Number of download events |
| `compatibility_checks` | Number of compatibility_check events |
| `sales_minor` | Sum of purchase amounts in minor units, per currency |
| `refunds_minor` | Sum of refund amounts in minor units, per currency |
| `orders` | Distinct orders paid |
| `disputes` | Distinct orders disputed |
| `repeat_buyers` | Distinct buyers today who already had an earlier, different order |
| `active_developers_28d` | Distinct developers who published a project or release in the 28 days ending today |
| `view_to_order_rate` | Orders today / project views today |
| `install_success_rate` | Installs reported successful today / installs reported today |
| `refund_rate_28d` | Of orders paid in the 28 days ending today, the share with any refund so far |
| `search_click_rate` | Of today's searches, the share with at least one click |
| `search_no_result_rate` | Of today's searches, the share that matched nothing exactly |

## Quality checks

These run every 15 minutes, and any violation raises an alert: a paid order missing from analytics after an hour, a
refund without a purchase, a refund larger than its purchase, an order paid twice, and an event dated in the future.
