---
section: fixes
cases: [1468]
---

### Namespace deletion texts now name both ways out of a lock that stayed

Three statements about who finishes a namespace deletion did not match what the
code does. No request, status or rule changed.

- **`DELETE /api/registry/namespaces/{prefix}` declared that a lock it could not
  release stays locked "until resume-delete finishes its deletion".** The detail
  that 503 reports for that case says the deletion "is finished by the recovery
  loop or by resume-delete", and both do run: the loop picks up the journal,
  which is still `in_progress`, once its claim lease expires, and builds the
  steps the failed run left unstored (`_finish_building`). The declaration now
  names both finishers.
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

**Action:** none. The served 503 describes the answers it already gave, and no
client type, toolkit help or MCP tool text quotes the wording that changed.
