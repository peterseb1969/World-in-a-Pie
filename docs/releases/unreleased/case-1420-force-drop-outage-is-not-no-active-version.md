---
section: fixes
cases: [1420]
---

### A batch sync no longer mistakes an unreachable Template Store for "no active version"

A batch sync that asks Template Store for a template's latest **active**
version (asked whenever the version it holds is inactive) answered "none" in
two different situations: when no version is active, and when Template Store
did not answer at all. The second reading travelled on as the first, so a
force run that hit an outage skipped its drop-and-rebuild and the job finished
`completed` saying *"the template has no active version and no documents here"*
— an outage reported as a fact about the template, with nothing rebuilt and no
error to chase.

Template Store not answering now fails the job, naming the store and what was
asked (`Template Store unreachable while asking for the active versions of
<X> in <namespace>` / `Template Store answered HTTP 503 …`), before anything is
dropped. The same holds when the latest active version exists but its resolved
re-read (for a template that extends another) cannot be read. An honest answer
of "no active version" is unchanged: the eager table-ensure and, for a force
run with no documents, the drop are still skipped with that note.

This is not only the force path. The lookup runs for **every** job of a
template whose newest version is deactivated — a normal state, and the
instance-wide listing that starts those jobs is deliberately status-free — so
an instance-wide job, or one scoped to the template's own namespace, now fails while Template
Store cannot answer, where before it completed and synced its documents without
creating its table up front.

**Action:** none required to upgrade. A batch sync job that fails this way
failed on an outage, not on the template: re-run it once Template Store
answers.
