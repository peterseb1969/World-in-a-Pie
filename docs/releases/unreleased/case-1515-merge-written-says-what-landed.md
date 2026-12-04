---
section: fixes
cases: [1515]
---

### A failed merge's `details.written` says what landed

A merge that fails after its first write reports, per target namespace, what
it had already written (`details.written` on a `merge_partial` error). It
named the steps that had run through, not what they wrote:

- **A namespace with no definitions to write was listed as having received
  them.** That step was named whether or not the archive brought any new
  definitions, names or retirements. It is now named only once a row it
  wrote has landed.
- **The documents were named only after the whole step, including the steps
  that follow it.** So a failure in the synonym release, the reporting
  verification or the restore provenance reported a namespace's documents as
  missing — and so did a failure partway through the step's inserts, although
  the batches before it stayed in the live namespace.

The documents step is now recorded by the rows it lands. The first row that arrives names
the documents step, so a merge whose second document batch fails after the
first one is written reports `merge_partial` naming the documents — and a step
that lands no row names nothing.

Under `older_versions: keep`, the error for a batch whose landed rows could not
be checked no longer says a document "may hold two active versions" as if that
were a fault: it says their older versions stay active, as `keep` has it.
