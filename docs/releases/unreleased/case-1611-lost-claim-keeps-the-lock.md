---
section: fixes
cases: [1611]
---

### A deletion run that lost its journal no longer unlocks the namespace

A namespace deletion whose run stopped writing for longer than the 15-minute
lease can be taken over by another run, which goes on deleting. If the first
run's journal build then failed, it undid its start and unlocked the
namespace, while the other run was deleting it. That run then read the
namespace as created again, kept every remaining step undone, and the
namespace stayed live and partly deleted, with `resume-delete` refused. The
undo now checks the run's claim on the journal just before the unlock: a run
that lost it leaves the lock to the run that holds the journal, and its
`DELETE` answers 409.
