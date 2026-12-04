---
section: fixes
cases: [1489]
---

### A superseded run now notices the registry and the committed specs

`wip-test.sh` installs `components/registry/requirements.txt` into the shared
venv beside every component that has its own, and wip-auth's CI recipe installs
it too; def-store, template-store, document-store and wip-auth tests import
registry source. Each of the five services whose spec is committed compares the
OpenAPI document its app builds with `schemas/<service>.json`, and the MCP
server regenerates its tool schemas from every document in that directory. Only
the toolkit watched the registry, and nothing watched `schemas/`, so a commit to
either could land while a run was in flight and that run still reported as
finished against current code.

`scripts/upstream_overlap.py` now watches, per component: the registry where its
install pulls it in and for wip-auth, the component's own spec document where one
is committed, and the whole `schemas/` directory for the MCP server.

**Action:** nothing to change. A run can be superseded (exit 75) by a commit it
did not notice before; rebase and rerun as the wrapper's `superseded:` line says.
