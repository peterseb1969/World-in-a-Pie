---
section: fixes
cases: [1472]
packages: [wip-client]
---

### `/validate` describes the answers its two doors give

`ValidateValueResponse.error_code` said `invalid_request` was a bulk item's,
for an item naming no terminology, and that a single `/validate` naming none
was refused with HTTP 400. It is neither: `/validate` and `/validate/bulk`
answer `invalid_request` in the body, for an identifier with no namespace to
resolve it in — the request's `namespace`, a single-namespace key, or the one
an `ns:VALUE` names. A request body that omits `terminology_id` is a 422 on
both doors. The `namespace` parameter text now says a canonical id needs no
namespace unless it carries `:` (that form names a namespace of its own). The
endpoint text says a Registry that does not answer is refused with 503
`registry_unavailable`, not answered in the body. `@wip/client`'s README
showed `terminology_value`, a field CASE-1234 removed; its examples now send
`terminology_id` with a `{ namespace }` option.

**Action:** none. A caller already sending `terminology_id` and branching on
`error_code` in the 200 body meets what it met before.
