---
section: fixes
cases: [1410]
---

### A Registry outage met at a template's reference gates is named as an outage

A template write asks the Registry where its references live and what their
namespaces allow before it writes anything. When the Registry had already
answered the batch's earlier items and went silent at that check,
Template-Store wrapped the outage in the error it uses for a definition it
refuses. The batch could no longer see what had happened: the item that met the
outage carried `details.rule: "unreachable"`, and every item after it was tried
against the silent Registry and waited out its own timeout. On a route with no
items to carry the answer, the same outage came back as a client or server error
for a dependency that simply did not answer: **400** on activating a draft or
widening an edge type, **502** on reactivating a retired version (which mapped a
Registry fault to a bad gateway), and **500** on validating a template, where
nothing caught it at all.

The gates now hand the outage back as the platform's own error, which is what
the documented rule already asks of them. Create, update and delete refuse the
item that met it and every item after it inside the HTTP 200 with
`error_code: "registry_error"` and `details.rule: "registry_unavailable"`,
asking the Registry once for the batch; the refused item writes nothing, and the
items before it stand. A cascade names the outage on the child that met it, and
every route without items — `/activate`, `/reactivate`, `/validate`,
`/endpoints` — answers **503** with
`error_code: "registry_unavailable"` and nothing written — the status the
conventions reserve for that, and the one that tells a caller a retry is what it
is for.

**Action:** none required for a caller that branches on `error_code`: per item it
was `registry_error` and stays `registry_error`. One that recognised a failed
isolation check by `details.rule == "unreachable"` should match
`registry_unavailable` for a Registry that did not answer; `unreachable` remains
for the single check that stays the item's own — the caller's permission on the
target namespace could not be read. A monitor that read a 400, 502 or 500 on
those four routes as "the definition is wrong" should now branch on the status
first: while the Registry is down they answer 503, which is the retryable one.
