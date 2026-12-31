---
section: fixes
cases: [1687]
---

### Reporting-sync no longer reports a quiet install as stalled

The `processing_stalled` alert looked only at the time since the last document
event, so any install with nothing to sync for five minutes raised it, and
`wip-toolkit status` showed it as critical. It is now raised only while messages
wait and the worker processes none, of any type, for the threshold time: a long
terminology import does not raise it. A service stuck since its start does, and
so does one that fails every message.
While NATS does not answer for the consumer, the alert stays as it is.

The message names the number of waiting messages. In the alert's `details`,
`seconds_stalled` and `pending_messages` replace `seconds_since_event`.

**Action:** a webhook receiver that reads `details.seconds_since_event` of this
alert reads `details.seconds_stalled` instead.
