---
section: fixes
cases: [1495]
---

### The restore target texts and the job-status notes said more than the run does

No decision changed.

- **`namespace_map`'s target rule.** The form description closed with "A
  target may equal its source name only when that namespace is empty or
  absent", right after the fresh-mode sentence, so it read across both modes
  that take a map. It is fresh mode's: a merge requires its target to exist
  and does not ask that it be empty. The sentence opens "In fresh mode".
- **What a multi-namespace restore writes.** `BackupJob.namespace` said each
  namespace restores into itself. A merge or a fresh restore carrying
  `namespace_map` writes each namespace to its mapped target instead; the
  description now names both cases and still sends the reader to `namespaces`
  for the set.
- **The backup design doc's Mode 1.** Its **Uses** line offered `restore` as
  an "exact clone of a namespace to a new name (with `target_namespace`)",
  which Mode 2 and the engine contradict, and the Restore bullet called the
  redirect "the pre-existing behaviour". Both now say a plain restore writes
  each archived namespace into its own name and refuses a `target_namespace`
  that differs.
- **Which event marks a job RUNNING.** Two notes on the job-record writer said
  the first event of a run that lands marks it RUNNING. A `warning` event
  appends to `warnings` and returns before that step, so a record whose run had
  emitted nothing but a warning still reads PENDING. The notes name the first
  non-warning event; a test pins that a warning leaves a PENDING job PENDING.

**Action:** none. No verdict, value or decision changed: one served
description (`namespace_map`), one model description, two comments and two
design-doc lines read differently. `schemas/document-store.json` is regenerated
with the `namespace_map` wording; `BackupJob` is not a response model, so the
spec never carried its description.
