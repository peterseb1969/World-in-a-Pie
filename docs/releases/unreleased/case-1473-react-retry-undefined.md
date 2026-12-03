---
section: fixes
cases: [1473]
packages: [wip-react]
---

### @wip/react: `retry: undefined` keeps the reporting hooks' no-retry default

`useReportQuery` and `useIntegrityCheck` default to `retry: false`, because the
server keeps running a query or a scan after the client stopped waiting. That
default was set by spreading `{ retry: false }` before the caller's options, so a
caller who passed `retry: undefined` — an options object whose `retry` was filled
from a variable that was sometimes unset — overwrote it with `undefined`. TanStack
Query reads an undefined `retry` as its own default, 3 retries in the browser, so
such a page paid for the same server-side work four times.

Both hooks now resolve the key after the options spread:
`retry: queryOptions.retry ?? false` in `useReportQuery`, where `queryOptions` is
the caller's options minus `maxRows`, `timeoutSeconds` and `namespace`, and
`retry: options?.retry ?? false` in `useIntegrityCheck`, whose options argument is
optional. A caller's explicit `retry` still wins:
`{ retry: 2 }` retries twice, `{ retry: true }` asks for the query layer's
default.

**Action:** none required. A page whose `retry` came through as `undefined` now
gets one attempt instead of four when the call does not answer; to ask for
retries, pass a number, `true` or a function.
