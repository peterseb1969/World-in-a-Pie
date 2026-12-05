---
section: fixes
cases: [1588]
packages: [wip-client]
---

### `@wip/client`: `awaitSync`'s poll keeps to the deadline, and the integrity wait is not capped at 1800 s

- `reporting.awaitSync` sets each poll's timeout to the time left plus the 10 s
  response grace, instead of letting the client's 30 s default floor it, so a
  poll to a server that never answers is cut off at the time left plus the grace
  rather than 30 s in. A 408 — the server stopping the query — ends the wait only
  once the deadline is reached; a poll the route's 300 s maximum cut short is
  polled again.
- `reporting.getIntegrityCheck` no longer caps a limited scan's wait at the full
  scan's 1800 s: it matches the server's budget — 0.012 s per document, at least
  120 s — which past 150 000 documents runs longer than a full scan, clamped only
  at the largest delay a `setTimeout` holds.
