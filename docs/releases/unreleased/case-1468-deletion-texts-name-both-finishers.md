---
section: fixes
cases: [1468]
---

### Namespace deletion texts now name both ways out of a lock that stayed

Three statements about namespace deletion locks did not match what the code does —
who finishes a deletion whose lock stayed, and what the lock's journal stamp
defends. No request, status or rule changed.

- **`DELETE /api/registry/namespaces/{prefix}` declared that a lock it could not
  release stays locked "until resume-delete finishes its deletion".** The detail
  that 503 reports for that case says the deletion "is finished by the recovery
  loop or by resume-delete", and the declaration now names both. The two are not
  equally ready. This failure happens before the deletion run starts, so it
  leaves the journal `in_progress` and building, still claimed by the run that
  failed: both roads wait out that run's 15-minute claim lease, counted from its
  last heartbeat, and the loop has to be running to take the journal at all.
  `start_recovery` is called at startup, after a run that leaves its journal
  open, and when a step defers; a failed start does none of these. So the way
  out an operator can take is `resume-delete`, once the lease expires. Whoever
  takes the journal builds the steps the failed run left unstored
  (`_finish_building`).
- **The CASE-1421 and CASE-1454 notes counted two locks on one name among what
  the lock's journal stamp defends** — a second deletion taking the lock after an
  ID-preserving restore brought the namespace back. The unique
  `one_open_journal_per_namespace_idx` index lets at most one journal per prefix
  sit in `in_progress` or `failed`, so that second deletion is refused at
  `_open_journal`, which stores its journal before any lock is taken; a
  `resume-delete` of a `completed_with_warnings` journal meets the same index when
  it claims it (`_claim` returns None). An install that already held duplicates
  before the index was introduced is the exception `ensure_one_open_journal_index`
  names at CRITICAL and leaves to an operator. Both notes now describe the three
  checks that read the stamp without claiming that case.

**Action:** none: no rule changed, and no client type, toolkit help or MCP tool
text quotes the wording that changed. An operator who gets that 503 finishes the
deletion with `resume-delete` once the claim lease has run out.
