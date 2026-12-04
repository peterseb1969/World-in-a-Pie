---
section: operational
cases: [1500]
packages: [wip-auth]
---

### "Trusted header auth: user=… groups=…" is no longer one line per request

CASE-1405 throttled the API-key usage line and left its twin unthrottled in the
trusted-header provider. Registry is the one service whose manifest trusts proxy
headers (`WIP_AUTH_TRUST_PROXY_HEADERS`), and the gateway asserts `X-WIP-User` on
every request it takes a session for, so registry logged this line once per
authenticated request at INFO. It is now logged at INFO the first time a process
sees a user and after that at most once an hour per user, so it still shows which
identities come through the gateway. Every use is logged at DEBUG.

**Action:** none.
