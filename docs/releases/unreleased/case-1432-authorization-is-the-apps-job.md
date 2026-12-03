---
section: fixes
cases: [1432]
---

### The docs no longer promise per-user authorization or per-user audit for app traffic

What a user may do inside an app has always been decided by the app's key. The
platform's own papers said otherwise in three places: that `@wip/proxy` forwards
`X-WIP-User` to WIP, that a per-user audit trail was **Verified — full chain**, and that
gateway-managed Shape A is what you pick when "you need per-user authorization". They now
state what holds, and say plainly that authorization inside an app is the app's job.

What holds: the edge decides who may open an app and hands the app `X-WIP-User` and
`X-WIP-Groups`; `@wip/proxy` sends WIP the app's key and nothing that names a person;
and that key is `admin` on the namespaces the app owns — or, for an app declaring
`privileged_key: true`, the install's master key, which is unrestricted on every
namespace. So every user an app admits can do whatever its key may do — writes and
deletes included — until the app's own code says otherwise, and a record an app writes
is stamped `created_by: apikey:app-<name>` rather than the user (`apikey:legacy` for a
privileged-key app). Groups are the user's as of their login: read once into the gateway
session (`SESSION_MAX_AGE`, 24 hours by default), and the 15-minute app-session renewal
re-reads that snapshot instead of consulting Dex, so a group granted or revoked in Dex
bites at the user's next login, or at session expiry.

**Action:** if your app assumed the platform limited what its users could do, it did
not. Check `X-WIP-Groups` yourself on every route that writes with your app's own key,
and treat a request that arrives with no identity — which is what a route declared
`auth_required: false` gives you — as no permission, not as an empty group list. A route
that writes with the *caller's* key is the exception: there the caller's key and its
grants are the permission, and the platform checks them. To keep the person on a record,
store `X-WIP-User` in a field of your own template. Attribution of app traffic to a
user, and rules applied per record inside WIP, are not built: whether they become
platform features is open, and `docs/design/authentication-authorization.md` ("Who
authorizes an app user") records the reasoning and what reopening it would take.
