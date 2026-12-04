---
section: fixes
cases: [1509]
packages: [wip-client]
---

### `@wip/client`: reporting timeouts read their inputs as numbers, and `awaitSync` waits out only a missing table

- `reporting.runQuery`, `readViewRows`, `exportTableCsv` and `exportQueryCsv`
  read `timeout_seconds` / `timeoutSeconds` as a number and cap it at the
  route's maximum (300 s, or 600 s for the exports). A string `"300"` used to
  give a client timeout of about 8 h; a value that is not a positive number
  now gets the server's default.
- `reporting.getIntegrityCheck` reads `document_limit` as a number: `"0"` is a
  full scan (1800 s), a value that is not a finite number counts as 0, and the
  wait is capped at the full scan's 1800 s.
- `reporting.awaitSync` waits out a missing table or schema, a 5xx and a network
  failure; any other SQL error, a missing column included, is thrown at once.
  Each poll asks the server to stop at the time left, so the wait ends at most
  about 11 s after its deadline (it could overrun by up to 40 s), and a server that
  stops the query (408) ends the wait. Its timeout message names the last
  poll's error only when that poll failed.
