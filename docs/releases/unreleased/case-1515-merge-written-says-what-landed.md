---
section: fixes
cases: [1515]
---

### A failed merge's `details.written` says what landed

A merge that fails after its first write reports, per target namespace, what
it had already written (`details.written` on a `merge_partial` error). It
recorded the steps that had run, not what they wrote:

- **A namespace with no definitions to write was listed as having received
  them.** A merge whose archive brought no new definitions, names or
  retirements, and whose documents then failed in the first namespace, was
  reported as a partial merge although nothing had been written. The
  definitions step is now recorded only when it had something to write, so
  that failure is the plain refusal.
- **Documents that landed could be listed as not written.** The documents were
  recorded only after the synonym release, the reporting verification and the
  restore provenance that follow them. A failure in one of those reported the
  namespace's documents as missing. They are now recorded as soon as they land.

Under `older_versions: keep`, the error for a batch whose landed rows could not
be checked no longer says a document "may hold two active versions" as if that
were a fault: it says their older versions stay active, as `keep` has it.
