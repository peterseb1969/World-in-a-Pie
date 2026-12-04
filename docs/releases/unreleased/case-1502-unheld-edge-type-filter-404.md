---
section: action-required
cases: [1275, 1502]
---

### A relationship type filter naming a template the store does not hold answers 404

**Behavior change:** `GET /documents/{id}/relationships?template=…` and
`/traverse?types=…` answered an empty page when the filter named a template
whose documents are there but which template-store does not hold at all, not
even unresolved (for example a restore that left the template's rows out
while its Registry entry survived). That page read as "no edges of this
type". Both now answer **404**, naming every such template by id.

Without a filter the same state is not refused: a listing with no filter
cannot tell an edge type whose row is missing from an entity template whose
row is missing, so it leaves those documents out.

**Action:** callers that filter on an edge type must handle the 404. An
operator who sees it should restore the template's rows (for example from
the archive the namespace was restored from).
