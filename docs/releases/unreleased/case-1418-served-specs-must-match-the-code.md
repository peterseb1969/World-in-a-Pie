---
section: action-required
cases: [1418]
packages: [wip-auth]
---

### A committed OpenAPI spec that no longer matches its service fails CI

`schemas/*.json` is the source the MCP tool schemas are generated from, and
the contract `@wip/client`'s hand-written types are meant to mirror. It is
refreshed by hand from running containers, and nothing compared it with the
code: a route, a field or a description could change while every surface built
from it went on describing the previous contract. (Whether the client's types
match the spec is not checked by this gate.)

Each of the five services whose spec is committed (registry, def-store,
template-store, document-store, reporting-sync) now rebuilds its own OpenAPI
document in process and asserts the committed file equals it — no container and
no database needed, under a second per service. A mismatch fails naming the
JSON pointers that moved, up to ten of them plus the total.

**Action:** after any change to a route, a response model or a served
description, run `./scripts/update-schemas.sh` and commit the refreshed specs
(then the MCP generator it names, and `@wip/client`'s hand-written types — its own
test compares them with these specs; see the script's closing lines). A branch
whose specs are stale is not mergeable.
