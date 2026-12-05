---
section: fixes
cases: [1586]
---

### A replay stream delete NATS did not answer in time is swept again

A delete of a replay stream that NATS did not answer in time was counted as a
refusal, and the startup sweep does not rerun a refusal, so the stream stayed
in NATS until the next restart's sweep. A timed-out delete now counts as
unanswered: the startup sweep reruns the pass, as it does after a dropped
connection. The
cancel route's response message also says whether the stream is gone, instead
of always claiming it was deleted.

**Action:** none.