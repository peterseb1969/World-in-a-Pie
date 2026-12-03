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
  retirements named the definitions step all the same. It is now recorded only
  when that step has something to write.
- **Documents were named by which step failed, not by whether rows arrived.**
  They were recorded once the documents step had returned whole. So a failure
  in one of the steps after it — the synonym release, the reporting
  verification, the restore provenance — reported the namespace's documents as
  missing, and so did a documents step that failed partway through its
  inserts, although the batches before it stayed in the live namespace. For the
  common merge, whose definitions match the target's so its definitions step
  writes nothing, that left nothing named at all: the job read as failed with
  no write, where rows had landed. A step is now recorded by the rows it
  lands — the first one names it, and a step that lands no row is not named.

Under `older_versions: keep`, the error for a batch whose landed rows could not
be checked no longer says a document "may hold two active versions" as if that
were a fault: it says their older versions stay active, as `keep` has it.
