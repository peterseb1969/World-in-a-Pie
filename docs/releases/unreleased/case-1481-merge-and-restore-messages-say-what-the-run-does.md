---
section: fixes
cases: [1481]
---

### Three restore and merge texts said more than the run does

No decision changed.

- **The merge's dropped-edge advice.** A reference refusal appended its note
  about edges `drop_unresolved_edges` left out whatever the missing entities
  were, so a term or template refusal carried it too. Such an edge is a
  document, so the note now rides only a refusal that names a missing document.
  Where it does appear it sends the operator to the job's warnings, which say
  how many edges the run left out that way: this refusal carries no structured
  account, so the per-edge list the plan assembled never reaches the job
  record.
- **The reporting catch-up line.** Its second figure summed five term tables and
  was labelled `term-table rows`, while `term_names` counts the terms that have
  name rows rather than rows. The line now reads
  `[kb] reporting catching up: 1000 of 1000 document rows, 200 on the term tables (rows, plus terms with name rows)`.
- **Which verdicts warn.** The engine's comments and
  `docs/deployment/backup-restore.md` said a `failed` or `unverified` verdict is
  a warning naming the re-sync to run. That holds for a verdict reporting-sync
  answers with, and for an outage, which warns once per run. The verdicts this
  phase records without an answer to record carry no warning of their own:
  documents skipped, no reporting-sync to ask, or an answer carrying no verdict.
  On an install that deploys no reporting-sync the phase is that silent, but the
  run still warns once — at the precondition, that reporting-sync was unreachable
  and the stale-schema gate did not run.

**Action:** none. No verdict, value or decision changed — two progress and error
messages, and the texts that describe them, read differently.
