---
section: action-required
cases: [1418]
packages: [wip-auth]
---

### A committed OpenAPI spec that no longer matches its service fails CI

`schemas/*.json` is the single source the MCP tool schemas and
`@wip/client`'s generated types are built from. It is refreshed by hand from
running containers, and nothing compared it with the code: a route, a field or
a description could change while every generated surface went on describing the
previous contract.

Each of the five services whose spec is committed (registry, def-store,
template-store, document-store, reporting-sync) now rebuilds its own OpenAPI
document in process and asserts the committed file equals it — no container and
no database needed, under a second per service. A mismatch fails naming the
JSON pointers that moved, up to ten of them plus the total.

**Action:** after any change to a route, a response model or a served
description, run `./scripts/update-schemas.sh` and commit the refreshed specs
(then the two generators it points at). A branch whose specs are stale is not
mergeable.
