---
section: action-required
cases: [1418]
packages: [wip-client, wip-react]
---

### The TypeScript libraries' tests are now type-checked, against a shrinking baseline

Both `@wip/client`'s and `@wip/react`'s `tsconfig.json` excluded `tests/`, so
26 test files — more than a third of the two libraries' TypeScript — were
never type-checked. `vitest` transpiles with esbuild, which strips types and
reports nothing: a test could call a client method with the wrong number of
arguments, or assert a response field the type does not have, and stay green.
Eight of the errors that lifting the exclusion revealed assert a field no
response type defines, three of them against a name the client's own types
declare differently — an upload read as `url` where `types/file.ts` says
`download_url`, namespace stats read as `total_entries` where
`types/registry.ts` says `entity_counts`.

Lifting the exclusion revealed 64 errors. 21 of them were the four tests that
read the libraries' sources and READMEs through `node:fs`: neither library had
`@types/node`, so their file walks were not checked at all. Both libraries now
carry it as a dev dependency, and those 21 are gone. The other 43 are fixes to
test code, so CI does not go red for them today: `scripts/check-ts-test-types.py` counts them per file and error code
against `scripts/ts-test-types-baseline.json` and fails on any pair that grew —
keyed per pair so one fix elsewhere cannot pay for one new error here — and
also on any pair that shrank, which keeps the baseline from sitting looser than
the code. Burning the backlog down is CASE-1436, and its progress is visible as
this file getting smaller.

The gate also refuses to pass while checking nothing, which is how the
exclusion stayed invisible: a config whose `exclude` re-inherits `tests/`, an
`include` naming no test file, a run where `npm` is absent, and
`--write-baseline` while any library was not actually type-checked are each a
named failure.

**Action:** after changing anything under `libs/wip-client/tests/` or
`libs/wip-react/tests/`, run `npm run typecheck:tests` in that library. New
errors must be fixed; when you clear some, run
`python3 scripts/check-ts-test-types.py --write-baseline` and commit the
smaller baseline.
