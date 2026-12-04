---
section: fixes
cases: [1556]
packages: [wip-auth]
---

### A Registry that refused is reported as a refusal, and one that failed as the outage

- **Isolation gates.** document-store's inbound gate and reference validator,
  and template-store's inbound gate and reference check, reported every failed
  namespace lookup as the Registry outage. A lookup the Registry refused (a
  4xx, or a row refusing an id) now stays a refusal: the item answers
  `error_code: registry_error` without `details.rule: registry_unavailable`,
  and in template-store it no longer latches the outage for the rest of the
  batch. A lookup the Registry did not answer is still the outage.
- **The namespace-settings read.** `wip_auth`'s `get_namespace` raised a plain
  `RegistryError` for every failure, a dropped connection included, and both
  stores' isolation checks reported each as the outage. It now raises
  `RegistryUnavailableError` for a Registry that did not answer (a transport
  failure, a 5xx, a 429, a 200 whose body is not a namespace record) and
  `RegistryError` for any other status; a 404 still answers "no such
  namespace". The isolation checks report the first as the outage and the
  second as a refusal. reporting-sync's `POST /maintenance/orphan-schemas`
  answers a Registry that did not answer with **503**
  (`error_code: registry_unavailable`), where it answered 502, and still
  drops nothing; a refused lookup stays 502.
- **The business-key lookup.** document-store's lookup of a document by its
  Registry primary key read every non-200 as the outage. A 4xx, or a row that
  refused the item, is now a refusal; a 5xx, a 429, a dropped connection, or a
  row coding the Registry's own failure stays the outage.
- **Inline synonyms.** A row of the Registry's synonym answer that codes its
  own failure was folded into `synonym_conflict`, and with
  `on_synonym_conflict=warn` the document was written without that synonym. It
  is now the outage in either mode: the synonyms added in the call are rolled
  back and the item answers `details.rule: registry_unavailable`. A row the
  Registry answered `forbidden` was dropped without a warning or an error; it
  is now a refusal like any other (a warning under `warn`, `synonym_conflict`
  under `fail`).
- **Bulk minting.** An outage row's message now carries the Registry's own
  code, its rule and `failed_index` when it gives them, and "no reason given"
  when the row has no message, where it read "Registry error: " with nothing
  after it.

**Action:** none. A caller that branches on `details.rule: registry_unavailable`
reads each case correctly; one that treated every `registry_error` as retryable
should retry only those carrying that rule.
