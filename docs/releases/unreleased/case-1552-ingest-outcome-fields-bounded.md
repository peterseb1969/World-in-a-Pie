---
section: action-required
cases: [1552]
---

### Ingest: a correlation_id is at most 256 characters, and an outcome's error is cut when it would not fit

- **correlation_id.** An ingest message's `correlation_id` must be 1 to 256
  characters. ingest-gateway files the outcome under it verbatim, and an
  unbounded id could make the outcome too large to publish. A message with a
  longer id is acked without an outcome, as a message with no
  `correlation_id` is, and counted in `messages_without_outcome`.
- **error.** An outcome over the bus's message limit was published with its
  answer cut to counts. When that is still not enough, its `error` is now cut
  to its first 500 characters too. A refused envelope's error lists every
  invalid field and could be the oversized part.
- **A failed ack on the last delivery.** When ingest-gateway stored an outcome
  but could not ack (or term) the message on its last allowed delivery, it
  logged that a redelivery would follow and did not count the message. The
  server does not redeliver past that delivery, so the message is now counted
  there, under its stored outcome (`messages_gave_up` too, when it gave up),
  and the log says it will not be delivered again.

**Action:** a producer whose correlation ids can exceed 256 characters must
shorten them (a hash of a long key is enough); until then those messages get
no outcome to read back.
