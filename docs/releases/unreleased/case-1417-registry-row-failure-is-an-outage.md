---
section: fixes
cases: [1417]
packages: [wip-auth]
---

### A Registry that answers 200 with a failed row is an outage, at every minting site

The Registry answers every write as a bulk envelope: one row per item, and
the request succeeds at the HTTP level even when its database write fails.
So a Registry whose Mongo write went wrong (a failover, a collection error,
a batch that stopped at an earlier item) answered with a row shaped exactly
like a refusal of the request. document-store classified only the status
above the rows, which CASE-1407 fixed for 5xx and 4xx: a failed row was left
reading as an answer about the document.

A row is now read by what it codes, wherever document-store mints or
registers against a 200 — file-id minting on upload, document-id minting for
one document and for a bulk create, auto-synonym registration, and the inline
synonyms a create carries. The
Registry's own failure (`internal_error`, including a stopped batch, or a code
that names no decision about the item) is the outage: the item carries
`details.rule: registry_unavailable`, and `POST /api/document-store/files`
answers it 503 like a Registry that could not be reached, where it answered
502 before. An import stops at that row and its job ends failed, with the
rows after it skipped; before, it ran to the end of the file and completed,
reporting every row as refused.

What the Registry settled stays a refusal, with the answer unchanged: a taken
key or entry_id (`already_exists`), a namespace or entity that is not there
(`not_found`), a malformed request (`invalid_*`), a synonym whose key another
entry holds (`synonym_conflict`). A 4xx stays a refusal (502). In the bulk
auto-synonym stage each document keeps its own verdict: only the ones whose
row reported the fault read as outages, and a document whose synonym was
recorded is untouched.

The same rule applies to `wip_auth`'s bulk namespace lookup, which the release
notes already promised would name an outage: an `error` row for an id now
raises `RegistryUnavailableError` (HTTP 503) instead of a plain
`RegistryError`, while a row that refused that id still raises
`RegistryError`.

One clarification, for callers that branch on the exception rather than the
answer: there is no single Registry-outage class. `RegistryUnavailableError`
covers the read paths and every service that lets an outage leave the request;
document-store's write client raises its own `RegistryUnreachableError`, which
is a `RegistryError` so that per-item write handlers catch it. The two share no
base. An answer distinguishes an outage from a refusal by
`details.rule: registry_unavailable` — present for both classes, absent for a
refusal — and that remains the contract to branch on.
