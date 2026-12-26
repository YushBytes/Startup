# Versions, offers and licences

Status: **proposed**. Written for Phase 5 and tested locally. **Nothing can be bought yet.** Reviews are described in
[publishing](publishing.md), routes in the [HTTP contract](../contracts/core-http.md).

## Versions

A version (`release`) joins a label, notes, one file that Person 3 has reported on, and what the developer declares.

| Status | Meaning |
| --- | --- |
| `draft` | The team can change it, unless it is with a reviewer |
| `published` | Fixed for good. New customers get the newest one |
| `withdrawn` | No new customers. Those who have a right to it keep it. The owner cannot undo it |
| `suspended` | Nobody can download it. A moderation decision (`revoke_access`) |

- A label is never used again in the same project, also after a withdrawal. Capitals and a leading `v` make no difference.
- A file belongs to one version, and an ID of a file always means the same bytes. So the version, the review and the checksum always match.
- Old versions stay visible with `is_latest: false`.
- **A later scan counts at once.** While the file of a published version is not `passed`, nobody new can get it and its offers disappear.
  When it passes again they return. Both are in the audit log. Existing customers follow with Phase 7.
- `compatibility` joins Person 3's results with `declared_systems`. A declaration without a test is shown as `unknown`, `declared`.

## Offers

An offer says what a customer gets, for which price, under which licence. The two kinds are never mixed:

| Kind | What the customer gets | Today |
| --- | --- | --- |
| `source_code` | The file, paid once | Can be reviewed and shown |
| `hosted` | Access to the developer's service, once, `monthly` or `yearly` | Can be written as a draft only. `HOSTED_OFFERS` stays off until access and renewals work |

| Field | Rule |
| --- | --- |
| `amount_minor`, `currency` | Whole paise or cents, 0 or 50 to 100 000 000. Currencies: `OFFER_CURRENCIES`, now USD, EUR and INR |
| `licence_code` | One of `GET /licences` (SPDX, the version is part of it), or `custom` with `licence_version` and the full `licence_text` |
| `max_users` | Only with custom terms |
| `update_months` | Later versions the customer also gets: 0 none, `null` all |
| `support` | What help to expect. Empty means none |

An offer is `draft`, then `active` when its submission is published, then `retired`. **The terms of an active offer never change.** A new price
is a new offer with the same reviewed terms (`reprice`); other terms need a new review. A project has at most 20 offers that have not ended.

`GET /catalogue/{slug}` shows only offers a customer could take now. The catalogue can be filtered by `distribution` and `free`.

## Rights

For every version the developer says whether it contains work by others, and under which licences. For every submission they confirm that
they may distribute it. The API then marks what a person has to look at:

| Flag | Meaning |
| --- | --- |
| `components_not_listed` | It contains work by others, but no licence is named |
| `unknown_component_licence` | A licence is not in our list |
| `copyleft_component` | A component has a copyleft licence, and an offer has another one |
| `mixed_offer_licences` | The offers have different licences |

**A flag is a question, not a legal answer**, and no flag does not mean that all is well. The developer sees the flags too. A reviewer can
approve only by repeating them in `flags_accepted` and writing why they are fine. That is in the audit log.

## Example

```text
PUT  /internal/projects/{p}/files/{file}   Person 3: {"sha256": "…", "scan": {"state": "passed", …}, …}
POST /projects/{p}/releases                {"version_label": "1.0.0", "artifact_id": "{file}", "has_components": false}
POST /projects/{p}/offers                  {"kind": "source_code", "name": "Full source", "amount_minor": 1900, "currency": "USD",
                                            "licence_code": "MIT", "update_months": 12}
POST /projects/{p}/submissions             {"revision": 4, "release_id": "…", "offer_ids": ["…"], "rights_confirmed": true, …}
     a moderator approves
POST /projects/{p}/publish
```

## For the others

| Who | What |
| --- | --- |
| Person 3 | Never delete or replace a file that a version names, also when a project closes. Customers keep what they bought. There is no public address for files: downloads wait for the access check of Phase 7 |
| Person 4 | `release.published` is sent when a version goes live. `project.updated` also when offers or scans change. Versions that were live can be reported; `revoke_access` and `request_changes` are carried out, announced and reversed like decisions about projects. New audit action `release.changed` |
| Person 2 | Nothing changes. Versions and offers are not part of the analysis text |

## For the founders and counsel

- The list of standard licences, and whether the marketplace offers its own standard terms for paid source code.
- What a flag must lead to, and what proof of rights is enough.
- Currencies and price limits, once the provider is chosen.
- Whether `update_months` and `support` are promises the marketplace enforces.
