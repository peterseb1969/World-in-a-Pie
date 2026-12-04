---
section: fixes
cases: [1548]
packages: [wip-auth]
---

### A namespace deleted during a settings lookup is not cached again, the Registry's /health read is bounded, and an expired runtime key past the deadline answers 503

- **Namespace settings.** `wip_auth.namespace_settings` cached its answer even
  when the cache was flushed while the lookup ran, so a namespace deleted
  meanwhile could be served from that answer for up to 5 seconds. Like the
  entity-namespace lookup beside it, it now caches nothing from a lookup
  during which the cache was cleared.
- **Registry `/health`.** After its MongoDB ping, `/health` reads the stored
  keys for `scoped_privileged_keys`. That read had no time limit, so a
  MongoDB that answered the ping and then went silent held the request open.
  It is now bounded (1.5 s), and a read that does not answer is the same 503
  as a failed ping, within the 5 s probe budget.
- **Runtime API keys past the deadline.** Past the runtime-key deadline the
  services answer 503 for any runtime key, since their copy can no longer
  vouch for it. A key that had also expired on its own was answered 401
  "API key has expired" when the deadline passed while it was being
  checked; it is now 503 too, as it already was from the key cache.

**Action:** none.
