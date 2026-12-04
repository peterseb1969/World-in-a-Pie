---
section: fixes
cases: [1442]
---

### The restore-reporting and failed-revival texts now say what the code guarantees

Three statements written for restore and revival said more than the code holds,
after CASE-1328 and CASE-1423 narrowed what they describe. Nothing about the
decisions changed.

- **"A restore never stops on reporting"** was stated flat, in the engine's
  comments and in CASE-1328's own heading. The verification phase after the
  documents is the one that only warns; the check before any write still refuses
  the job, over reporting tables that would shadow the restored data or
  bookkeeping tables that cannot be used — and the merge still refuses over
  unusable bookkeeping. `docs/deployment/backup-restore.md` already scoped it
  that way; the comments and the CASE-1328 heading and first paragraph now read
  the same.
- **A verdict value that no longer exists was still quoted.** The job model's
  `warnings` example read "reporting count-parity incomplete after its bounded
  wait"; `incomplete` is gone, so the example is now a verdict of `failed` or
  `unverified`. The same retirement left in the pre-catalogued action-required
  text — `verified`/`incomplete`/`unavailable`/`not_checked` with a per-namespace
  `gaps` list, and a fresh restore as `not_checked` — is corrected where it
  stands, per `docs/releases/unreleased/README.md`: the values are
  `verified`/`failed`/`unverified` with `reasons`, and a fresh restore is
  `unverified`.
- **A failed revival's Registry outcome was unconditional.** It has two
  conditions: the retire-again is best effort, so one the Registry does not take
  is logged and left for an applied
  `POST /api/document-store/maintenance/reconcile-synonym-lifecycle` —
  `{"namespace": "<ns>", "dry_run": false}`, since that request dry-runs by
  default — to settle, and where the repair gives back a concurrent writer's
  active head the document ends up active and its entry stays revived, which is
  what the Registry should say. `_undo_revival`'s docstring also named the wrong
  cause for that case: it described a write that had landed, when that write's
  own insert failed.
