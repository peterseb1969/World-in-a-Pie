---
section: fixes
cases: [1597]
---

### A wip-auth run now watches the committed specs

`wip-test.sh`'s upstream watch did not cover `schemas/` for a wip-auth run,
although wip-auth's tests read the committed specs directly — its
documented-error-code test globs every spec there and its typed-resolve test
reads `schemas/registry.json` — and wip-auth has no spec document of its own.
A commit to `schemas/` could land while a wip-auth run was in flight and that
run still reported as finished against current code, though the wrapper's
header, the helper's docstring and the scaffold's backend guide say a run
watches the specs its gates compare against.

`scripts/upstream_overlap.py` now lists wip-auth among the components that
watch the whole `schemas/` directory, as it already did for the MCP server.

**Action:** nothing to change. A wip-auth run can be superseded (exit 75) by a
commit to `schemas/` it did not notice before; rebase and rerun as the wrapper's
`superseded:` line says.