# Glossary

| Term | Meaning |
| --- | --- |
| Project | The canonical catalogue record for one piece of software. Owned by Person 1. |
| Release | A labelled version of a project. |
| Artifact | A stored file or package, linked to a project and release. Owned by Person 3. |
| Distribution | How a customer gets the software: `hosted` or `source_code`. |
| Offer | A price and licence for one distribution of a project. |
| Entitlement | A customer's right to one distribution. Hosted and source-code rights never imply each other. |
| Compatibility evidence | A manifest, scan, test or declaration behind a compatibility verdict. |
| Verification status | Whether a claim was checked, and by what. Self-declared is not verified. |
| Event | A record that a business change was committed. |
| Delivery | One event on its way to one consumer, with its own status and retries. |
| Dead letter | A delivery that used all its attempts and waits for a person. |
