---
section: fixes
cases: [1585]
packages: [wip-client]
---

### The migrate route's served text no longer contradicts itself

The migrate route's OpenAPI description said "always HTTP 200" and then that
operation-level problems "return a 4xx" — a problem with the request itself is
answered with a status and no `results`, not with 200. The description now
matches the response model: HTTP 200 carries every document's outcome in
`results`, and a problem with the request itself is answered with a status
(400, 404, 409, 422, 403 or 503) and no `results`. The same sentence in the
@wip/client migrate docs is corrected, and `schemas/document-store.json` and
the MCP tool schemas are regenerated from it.
