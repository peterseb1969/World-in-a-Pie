---
section: fixes
cases: [1687]
---

### Reporting-sync no longer reports a quiet install as stalled

The `processing_stalled` alert looked only at the time since the last document
event, so any install with nothing to sync for five minutes raised it, and
`wip-toolkit status` showed it as critical. It is now raised only while messages
wait and the worker processes none, of any type, for the threshold time: a long
terminology import does not raise it. A service stuck since its start does.
While NATS does not answer for the consumer, the alert stays as it is.

The message names the number of waiting messages. In the alert's `details`,
`seconds_stalled` and `pending_messages` replace `seconds_since_event`.

Reporting-sync's counters now cover events of every type. `events_processed`,
`events_failed` and `errors_by_type` in its metrics counted document events
only, and not every failure of those. A term, terminology, relation or template
event that failed and was dropped raised no alert, and `wip-toolkit status`
said "0 failed". The error-rate alert now sees it at the next check. Each failed
try counts, so an event that succeeds on a retry shows as one failure and one
processed.

The error-rate alert used to stay up until the next event arrived. It now ends
after ten minutes without one.

An event that fails its last try is now ended at NATS too. It used to stay
counted as unacknowledged for good, which the queue-lag alert adds up. Those
left from before do not raise the stall alert.

**Action:** expect higher numbers in `events_processed`. `wip-toolkit status`
warns from the first failed event until reporting-sync restarts, now for every
type of event; `--failed-events-warning` sets the threshold. A webhook receiver
that reads `details.seconds_since_event` of the stall alert reads
`details.seconds_stalled` instead.
