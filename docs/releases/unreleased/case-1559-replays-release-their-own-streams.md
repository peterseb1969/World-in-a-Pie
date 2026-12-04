---
section: fixes
cases: [1559]
---

### A replay frees its own NATS stream when the run ends

A replay publishes to a JetStream stream of its own (`WIP_REPLAY_<session>`, in
NATS memory). Until now the only path that deleted a stream during a run was
`cancel`: a session that completed or failed held its published documents there
until it fell out of the bounded session history, or until the 24-hour message
age. Nothing reads that stream. An app that wants replayed events takes the
`replay-subscriber` role and receives them live on `wip.replay.<session>.>`; it
has no JetStream access to the stream, so a stream kept past its run held bytes
for no reader.

The task that runs a replay now deletes its stream when the run ends, however it
ended — completed, failed or cancelled. `cancel` still deletes, for a run whose
task never started, and to retry a release NATS could not make. One flag on the
session records that the stream is gone, so those paths make one delete and
neither reports the other's stream as a failure. Eviction no longer deletes
streams: it forgets session state, which is all it can reach.

The exception stays as it was: a stream whose delete NATS refused or could not
attempt while the process ran is still there afterwards. The release that failed
logs it, and the next run's startup sweep deletes it.

**Action:** none.
