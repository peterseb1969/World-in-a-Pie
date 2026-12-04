---
section: fixes
cases: [1443]
---

### The integrity verdicts' own words now say what they can mean

The texts describing the scan verdicts were written before the last round of
verdict work and claimed more than the answers deliver:

- Reporting-Sync's aggregate `status` said `healthy` arrives "only when every
  service checked everything". A check the caller switched off changes no verdict
  and is named in `checks_disabled`, so `healthy` can follow a run that never
  looked at term references. `check_term_refs` is that aggregate's only switch,
  and the Document-Store scan it calls has no identity switch of its own, so a
  scan always looks at identity hashes; `check_identity=false` is a namespace
  validation job's. The description now scopes itself the way the fold already
  behaves, and Document-Store's verdict function carries the same exception in
  its docstring — its served description has had it for a while.
- Template-Store's `summary.checks_skipped` told the reader to "see
  checks_skipped", which is that very field. The count and the verdict now point
  at the list beside the status that holds one entry per reference.
- The MCP `validate_namespace` tool listed the four verdicts of a namespace
  validation job without naming `result.summary.checks_disabled` — the field that
  says which checks its own parameters switched off, and the reason a `healthy`
  job may have covered less than it looks.
- `docs/api-conventions.md` said `incomplete` fires "only for a dependency that
  did not answer", though Template-Store also records a reference that came back
  ambiguous — which referent was meant is not something its scan can settle.
  It said `summary.truncated` is "on a store" when only Template-Store carries it
  (the aggregate works Document-Store's limit out from `documents_checked` against
  `total_documents`). It said the aggregate mirrors `checks_disabled` without the
  caveat that a store predating the field reports nothing, so an empty list on a
  mixed-version install proves nothing about coverage. And it let
  `dependency_unavailable` read as the silent peer's own answer: it is
  Document-Store's code, naming the peer in `details.dependency`, while
  Template-Store has no such code and names a Registry outage `registry_error` and
  an unanswered def-store `unverifiable`.

**Action:** none. No status, verdict or list moves — only the text that describes
them, served in the OpenAPI specs, the MCP tool descriptions and the conventions.
