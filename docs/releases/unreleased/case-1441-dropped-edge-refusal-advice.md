---
section: fixes
cases: [1441]
---

### The merge's reference refusal admits it may be naming an edge it dropped itself

A merge run with `drop_unresolved_edges` leaves out an edge document whose
endpoint is not on this install, even though the archive carries it. A document
referencing that edge was then refused with *"neither the target holds nor this
merge supplies … Include the missing entities in the archive"* — advice that
sends the operator to reshape the archive when the merge had already left the
edge out, and listed it under `referents.dropped_edges` on the job.

The refusal now says so: one of the entities it names may be such an edge, and
the way through is to merge without the documents that reference it, or bring
its endpoint onto this install first. The decision is unchanged — the merge
still refuses rather than importing a reference that resolves to nothing.
