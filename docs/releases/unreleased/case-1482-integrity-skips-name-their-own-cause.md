---
section: fixes
cases: [1482]
---

### A refused or ambiguous reference is no longer reported as a silent service

Both integrity scans ask Def-Store per reference, and their texts and error
mapping were written when a skip meant one thing: a service that had gone quiet.
Two answers now read as what they are:

- **Def-Store's 400** for an unscoped value that lives in several namespaces —
  its own ambiguity answer, beside the 409 the shared identifier resolver sends —
  is read as an ambiguity. Template-Store's client recognised only the 409, so
  `GET /api/template-store/health/integrity` recorded such a reference as
  `"Def-Store did not answer: Failed to get terminology: 400 - …"`, a sentence
  about a service that had in fact replied. It now reads
  `"Ambiguous reference: …"`, carrying Def-Store's own words, and the scan keeps
  asking about the other references as it already did for a 409. This 400 carries
  no candidate list, only the namespaces inside its message; where a template
  validation does meet it, the reference is refused as one whose referent cannot be
  settled (`invalid_reference`) instead of `unverifiable` — activation is refused
  either way.
- A **4xx that is not about ambiguity** is now reported as
  `Def-Store refused the lookup: …`. `Def-Store did not answer` is reserved for a
  Def-Store that gave no answer at all (unreachable, or a 5xx), which stays the
  only thing that stops a scan asking it again.

Document-Store's scan drew the same line one level too high: `get_term` marked the
service down for any answer that was not 200 or 404, so one refused term latched
def-store for the rest of the run and `summary.checks_not_run` counted references
the scan never asked. A refusal now stops only its own reference; silence and a
5xx still stop the run. The refused reference is still counted as not run, and a
scan with an unchecked reference still answers `incomplete` at 200.

**Action:** none. No status or verdict moves. A caller that matched the skip
reason of a refused or ambiguous reference on `Def-Store did not answer` should
match on `checks_skipped` itself, or on the reason prefixes as written now:
`Def-Store did not answer`, `Def-Store refused the lookup`, `Ambiguous reference`.

### The verdict texts say what they cover, and the docs split a store's verdict from the aggregate

- Template-Store's `SkippedCheck` and the `/health/integrity` description said a
  skip means "Def-Store did not answer", and the startup log said it for every
  incomplete result. A skip can also mean an ambiguous reference or a refused
  lookup; both descriptions and that log line now name all three causes. The
  served OpenAPI spec (`schemas/template-store.json`) is regenerated.
- `docs/api-conventions.md` said a caller's `limit` never makes the verdict
  `incomplete`. That holds for a store's own verdict — neither store counts a
  limit into its unchecked checks. The aggregate has no `truncated` field of its
  own, so a service named in `services_truncated` does leave the overall status
  `incomplete` instead of `healthy` (a finding, or a store that gave no verdict,
  outranks it), which the text now says in both places.
- The CASE-1443 note claimed a `healthy` aggregate could follow a run that "never
  looked at term references or identity hashes". `check_term_refs` is that
  aggregate's only switch, and the Document-Store scan it calls has no identity
  switch either, so a scan always checks identity hashes; `check_identity=false`
  belongs to a namespace validation job. The note now says that.

**Action:** none.
