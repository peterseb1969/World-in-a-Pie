---
section: fixes
cases: [1411]
packages: [wip-react]
---

### @wip/react: the hooks for the long reporting calls no longer retry them

CASE-1411 made the client's five long reporting calls treat an attempt that ends
without an answer — a timeout, or a connection that broke mid-call — as final,
because the server keeps running an export, a query or a scan after the client
stopped waiting. A 502/503/504, where nothing ran, still retries on a GET. The
React hooks sat above that rule without knowing it: TanStack Query retries a
failed query **3 times by default**, so `useIntegrityCheck` and `useReportQuery`
re-issued a call that had already used its whole server-side budget — one page
view could run the same store scan four times, about two hours of work for a
check that was going to time out anyway.

Both hooks now default to `retry: false`, matching the call underneath them.
Every other hook keeps the query layer's retries, and a caller can still ask for
them on these two.

**Action:** none required. A page that wants this layer's retries passes them:
`useIntegrityCheck(params, { retry: 2 })`. A "retry" button is unaffected —
`refetch()` starts a new attempt either way.
