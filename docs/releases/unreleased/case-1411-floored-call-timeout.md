---
section: fixes
cases: [1411]
packages: [wip-client]
---

### @wip/client: a long reporting call's timeout is final, so one slow call is not run three times

The client retries a GET whose attempt timed out (default: 2 retries), and the
floors CASE-1253 raised for the long reporting routes applied to **each**
attempt. One slow call therefore paid for the same server-side work up to three
times, because the server keeps running an export or a scan after the client
stopped waiting for it: `reporting.exportTableCsv` at the server's 600 s limit
ran three exports over about 30 minutes, and `reporting.getIntegrityCheck()` on
a full scan ran three store scans over about 90 minutes.

A call that carries a floor — `reporting.runQuery`, `readViewRows`,
`exportTableCsv`, `exportQueryCsv`, `getIntegrityCheck` — no longer repeats an
attempt that ended without an answer: a timeout, or a connection that broke
mid-call (a proxy reload, a replaced container), is final. A 502/503/504 means
nothing ran, so it still retries — on a GET, and of the five only
`exportTableCsv` and `getIntegrityCheck` are GETs. A retried attempt gets its own
full timer. Every call without a floor keeps the configurable retry policy.

**Action:** none required. `retry: { maxRetries: 0 }` is no longer needed to keep
a floored call from re-running after a timeout or a dropped connection. There is
no per-call `retry` in @wip/client, so that same client-level option is still what
stops `exportTableCsv` and `getIntegrityCheck` from re-issuing on a 502/503/504 —
on every GET, not just those two. A timeout from a floored call means the server
did not answer within its own limit, so shorten the work — a smaller
`document_limit`, a lower `timeout_seconds`, a narrower export — instead of
calling it again.
