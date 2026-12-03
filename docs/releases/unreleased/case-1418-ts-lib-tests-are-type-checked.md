---
section: action-required
cases: [1418, 1436]
packages: [wip-client, wip-react]
---

### The TypeScript libraries' tests are now type-checked

Both `@wip/client`'s and `@wip/react`'s `tsconfig.json` excluded `tests/`, so
their test files — more than a third of the two libraries' TypeScript — were
never type-checked. `vitest` transpiles with esbuild, which strips types and
reports nothing: a test could call a client method with the wrong number of
arguments, or assert a response field the type does not have, and stay green.
Lifting the exclusion found 64 errors. Among them were tests asserting fields
the API never sent (an upload read as `url` where the answer has
`download_url`, namespace stats read as `total_entries` where they carry
`entity_counts`) and a test sending a backup parameter the server refuses with
400. All 64 are fixed, so the check starts clean.

`scripts/check-ts-test-types.py` runs in CI for each library and fails on any
type error in its tests. It also refuses to pass while checking nothing, which
is how the exclusion stayed invisible: a config whose `exclude` re-inherits
`tests/`, an `include` naming no test file, a test file tsc did not parse, a
run where `npm` is absent, and a run that exits non-zero without naming a type
error are each a named failure.

**Action:** after changing anything under `libs/wip-client/tests/` or
`libs/wip-react/tests/`, run `npm run typecheck:tests` in that library.
