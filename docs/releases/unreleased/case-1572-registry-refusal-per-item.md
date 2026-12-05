---
section: fixes
cases: [1572]
---

### document-store answers a Registry refusal on a write per item, not as a 500

The reference gates and the business-key lookup raise a `RegistryError` when
the Registry refuses a read they need. The write handlers that guard them
caught the outage classes but let that refusal through: a single create
answered 500, a multi-namespace bulk could answer 500 after earlier
namespaces' batches had landed, and a PATCH reported `internal_error`. They
now answer the refusal per item as `registry_error` with no `details.rule`
(the outage's rule is `registry_unavailable`), and a bulk keeps the other
items' results.
