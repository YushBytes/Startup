# Glossary

| Term | Meaning |
| --- | --- |
| User | A person with an account. Everyone is a customer; staff roles are added on top. |
| Developer profile | The public identity a user needs before creating projects. |
| Project | The canonical catalogue record for one piece of software. Owned by Person 1. |
| Collaborator | A user who may view or edit someone else's project. Only the owner publishes. |
| Submission | One request to review a project, and optionally a release, before it goes public. |
| Release | A labelled version of a project. |
| Artifact | A stored file or package, linked to a project and release. Owned by Person 3. |
| Artifact reference | What a release stores about its artifact: ID, checksum and scan outcome. Never the file or its location. |
| Distribution | How a customer gets the software: `hosted` or `source_code`. |
| Offer | A price and licence for one distribution of a project. |
| Order | A customer's request to buy one or more offers. Only the payment provider's confirmation makes it paid. |
| License | The terms a customer accepts. Copied into the order, so later edits do not change what was bought. |
| Entitlement | A customer's right to one distribution. Hosted and source-code rights never imply each other. |
| Compatibility evidence | A manifest, scan, test or declaration behind a compatibility verdict. |
| Verification status | Whether a claim was checked, and by what. Self-declared is not verified. |
| Event | A record that a business change was committed. |
| Delivery | One event on its way to one consumer, with its own status and retries. |
| Dead letter | A delivery that used all its attempts and waits for a person. |

## Easily confused

- **Project and release.** The project is the listing. A release is one version of it. A live project can have several.
- **Release and artifact.** Person 1 owns the release. Person 3 owns the file. The release only points to it.
- **Source-code purchase and hosted access.** Two distributions, sold as separate offers. Neither gives the other.
- **AI suggestion and published information.** A suggestion changes nothing until the developer accepts it, and nothing is
  public until a moderator approves it and the owner publishes.
- **Payment and entitlement.** A confirmed payment is the reason access is granted. The entitlement is the access. Downloads
  check the entitlement, never the order.
