---
section: fixes
cases: [1447]
---

### What stood beside the CASE-1432 correction, and the one app its key promise skipped

CASE-1432 rewrote the main statements about identity inside an app. This pass catches
what survived next to them, and one exception the new sentences left out. Nothing about
the decisions changed.

- **The auth-shape matrix promised per-user authorization and per-user audit.**
  "Per-user authorization on routes? A yes / B yes" read as a platform guarantee, and
  "Will every request look like 'the service did it'? A no / B no" was false for both.
  The matrix now asks whether your own route handlers can gate on the user's groups, and
  answers the audit row yes in all three shapes — the request reaches WIP under your
  app's key whichever you picked. The Shape-C failure row had named the symptom all
  three shapes share as its own; it now names the gap Shape C actually has, which is
  that your own code cannot tell who is asking either. And the guide's "unless the proxy
  forwards the user's identity and the receiving service trusts proxy headers" is gone:
  `@wip/proxy` sends the app's key and nothing that names a person, and the
  `forwardIdentity` option that copied them was removed in 0.9.0.
- **Four rows still described a console that is not in this repo.** The design doc said
  the console authenticates client-side via `oidc-client-ts` and sends its JWT to the
  services, put "Console user" on the audit diagram and on the traffic table, and
  credited `VersionHistory.vue` with showing the actual user "already". No code here
  uses either name. Those rows now name the mechanism — a caller presenting its own Dex
  JWT, or a privileged key asserting an identity — and say the console that does ship,
  react-console, is gateway-managed and reaches the services with the install's
  privileged key. The `VersionHistory.vue` row is marked for what it was: a check from
  2026-04-01 against the Vue console, since removed.
- **"Your app's key is `admin` on every namespace you own" left out the apps that hold
  no key of their own.** An app declaring `privileged_key: true` is given no derived key
  (`app_api_key()` returns none for it) and runs on the install's master key:
  unrestricted on every namespace, and its writes record `created_by: apikey:legacy`
  rather than `apikey:app-<name>`. React Console is such an app, and it is the docs' own
  Shape A example. The contract, the guide, the design doc and CASE-1432's entry now say
  so.
- **"Treat 'no identity' as 'no permission'" was not scoped.** It is the rule for a route
  that writes under the app's own key, and the wrong rule for a headless route that
  passes the caller's key through: `apps/wip-kb/wip-app.yaml` declares `/server-api/kb`
  `auth_required: false` for exactly that, and there a request with no `X-WIP-User` is a
  script whose own key the platform checks. The contract and CASE-1432's entry now say
  which routes the rule governs. The same sentence called `requireAdmin()` "that pattern"
  and listed two fail-open shapes; the scaffold's helper has a third — with no OIDC
  config and no gateway user it treats the request as open dev mode and lets everyone
  through — and the contract names it, pointing at the item above that says to mount the
  helper only under a protected route. Changing `requireAdmin()` to deny would be a
  scaffold behaviour change and was not done: the text says what the helper does today.
- **The ship card had compressed the route rule to one promise.** It carries the two
  contract facts it dropped — an empty or absent `allowed_groups` lets any logged-in
  user in, and behind the gateway an in-app `ALLOWED_GROUPS` check never runs — and
  scopes the write-route rule to routes using the app's own key. The card holds its
  budget: the additions came out of wording elsewhere on it.

**Action:** none, for the papers. No route, field or refusal changed and `requireAdmin()`
is as it was. But if you read "no identity = no permission" as applying to every write
route, read the contract's scoping first: a route you declared `auth_required: false` and
that writes with the *caller's* key is authorized by that key's grants at the platform.
