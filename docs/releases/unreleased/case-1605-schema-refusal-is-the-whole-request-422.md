---
section: fixes
cases: [1605]
---

### A schema refusal of a bulk item is the malformed-body 422, written down

The conventions doc listed "a failed validation" among the per-item outcomes
without saying whose check it meant, which read as the opposite of what the
stores do when the request schema itself refuses an item. One item in a batch
that breaks a schema rule — a wrong type, an unknown key, a model or field
validator — makes the body malformed, so the whole request answers 422 and
nothing is written. That is how the bulk doors of template-store, def-store,
document-store and the registry answer today: the body is parsed whole before
the handler runs. `docs/api-conventions.md` now says so: the per-item "failed
validation" is the store's own check on the item's data (`validation_failed`
with a `details.rule` naming the reason), and a schema refusal is the
malformed-body 422.

**Action:** none. No behaviour changes; the doc now matches what the stores
already do.