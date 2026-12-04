---
section: fixes
cases: [1501]
---

### The migrate and storage-delete specs state the statuses they answer

`POST /api/document-store/documents/migrate` published "Always HTTP 200" and
two per-document error codes. The route refuses a bad request with 400, 404,
409, 422 or 403, and one document can come back
`cross_namespace_relationship`, `reference_violation`, `registry_error`,
`dependency_unavailable` or `internal_error`; the served schema now names those.
The namespace storage-delete route promised "Always 200 once the guards pass" —
an object store this service cannot reach raises outside the per-key handling, so
that request answers 503 with no per-key report, which is what the text says
now. No response changed, only the contract published for it.

`docs/api-conventions.md`, `docs/data-models.md` and
`docs/design/document-relationships.md` were corrected in the same pass: the
status table gains the 403, 202 and 204 rows it lacked and names both 503
codes, the ambiguity rule adds def-store's 400 by-value fallback, `unchanged` on
a no-op PATCH states the relationship refusal that runs before it, the
authentication section lists the credential-free probe paths instead of "except
`/health`", and an edge's namespace rule reads `source_ref` only.
