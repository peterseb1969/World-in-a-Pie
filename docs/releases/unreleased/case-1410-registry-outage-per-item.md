---
section: action-required
cases: [1410]
---

### A Registry outage part-way through a template write refuses the items, not the request

The conventions tell app authors that a 503 means nothing was written.
Template-Store's create, update and delete broke that: when the Registry stopped
answering at item 3 of a batch, items 1 and 2 were already committed and the
whole request answered 503 — so a caller that retried the batch on that status
re-applied writes it had already made.

Those three routes now latch the outage the way Document-Store does. The item
that met it, and every item after it, are refused inside the HTTP 200 with
`error_code: "registry_error"` and `details.rule: "registry_unavailable"`; the
items before it stand and are reported as written; and the Registry is asked
once for the batch rather than once per remaining item. An outage while the
batch's identifiers are resolved or the caller's permissions are checked still
refuses the whole request at 503 with `registry_unavailable`, as before.

**Action:** none required — this is the behaviour the documented rule already
promised. A caller that treated a 503 from `POST`/`PUT`/`DELETE
/api/template-store/templates` as "retry the batch" can carry on doing exactly
that, and can now rely on it: such a 503 means nothing was written. A caller
that wants to know what *was* written reads `succeeded` and the per-item
results, which is where those answers were always carried.
