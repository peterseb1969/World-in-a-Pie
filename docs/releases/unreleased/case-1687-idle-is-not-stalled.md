---
section: fixes
cases: [1687]
---

### Reporting-sync no longer reports a quiet install as stalled

The `processing_stalled` alert looked only at the time since the last event, so
any install with nothing to sync for five minutes raised it, and
`wip-toolkit status` showed it as critical. It is now raised only while messages
wait and none is processed for the threshold time, counted from when they were
first seen waiting. While NATS does not answer for the consumer, the alert stays
as it is. Its message names the number of waiting messages.
