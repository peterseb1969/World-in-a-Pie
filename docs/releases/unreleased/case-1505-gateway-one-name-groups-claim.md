---
section: fixes
cases: [1505]
---

### A groups claim of one name is that one group at the gateway too

wip-auth reads a provider's single-name `groups` claim (`groups: "devs"`) as
the one group it names; the auth gateway dropped anything that was not a list,
so a user of such a provider logged in with no groups. The gateway now reads a
string the same way and holds it to the checks it already applies to a name
inside a list: what `X-WIP-Groups` cannot carry unchanged — an embedded comma,
surrounding whitespace, anything outside latin-1 — is still dropped with a
warning, and the federated group policy still applies to the result.

**Action:** a provider whose `groups` claim is a bare name now reaches its users
with that group; nothing changes for a claim that is a list.
