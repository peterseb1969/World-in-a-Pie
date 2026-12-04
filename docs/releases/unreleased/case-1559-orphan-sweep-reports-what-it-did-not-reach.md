---
section: fixes
cases: [1559]
---

### The startup replay-stream sweep reports what it did not reach

The startup sweep deletes the replay streams an earlier run left behind. Its
startup line carried the count of the deletes that worked, and that number
stood alone when NATS refused some of them or went away partway through:
`deleted 1` read as "the earlier run left one stream" when it had left
several and NATS answered the rest with an outage. A sweep that never got a
connection logged nothing at all.

The sweep now answers with three counts — streams NATS deleted, deletes it
refused, and names it did not reach before the connection went away — and with
whether the stream listing finished. A pass cut short runs again once NATS
answers, up to three times: the reported total covers every pass, and a rerun
re-lists, so a stream an earlier pass deleted is not asked for twice. A sweep
that ends short of that is logged as a warning naming what is left.

The `NATS has not connected after 60 s` notice follows the clock now: it
appears once, after 60 seconds have actually passed without a connection.
Before, a connection that dropped the moment it came up answered the wait with
false, and the notice fired at once for a NATS that had been connected.

**Action:** none; `deleted 0` with a clause after it means NATS, not the
earlier run, is why nothing was swept.
