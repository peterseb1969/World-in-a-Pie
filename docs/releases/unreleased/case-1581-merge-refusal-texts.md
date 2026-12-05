---
section: fixes
cases: [1581]
---

### A merge's partial-failure and dropped-edge refusal texts say only what the code guarantees

A merge that fails partway through its definitions step reported the target
as having received "definitions and their Registry entries", but the entries
are written after the definition rows, so a failure in between could claim
entries that were not yet written. The text now says the entries come with
the definitions only if that step finished.

A merge refusal over unresolved references attached the dropped-edge advice
— which points at the job's warnings — to any missing document. Those
warnings are emitted only when `drop_unresolved_edges` actually left edges
out, so the advice could name warnings that were never emitted. It now rides
the refusal only when a document is missing and edges were in fact dropped.