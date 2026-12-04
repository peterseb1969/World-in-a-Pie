---
section: fixes
cases: [1449]
packages: [wip-auth]
---

### The regenerate guidance names the hand edit the client types need

After a spec-affecting change, three texts told the operator to refresh the
specs and then run "the two generators it points at". Both exist, but only the
MCP server's refreshes a consumer. `@wip/client`'s types are hand-written: the
script step pointed at `scripts/generate-types.ts`, which writes
`src/types/generated/` — a directory that is git-ignored and imported by nothing
in the library. Following the advice refreshed no consumer and left the
client's types where they were.

The script's closing lines, the failure message the spec-currency gate raises,
and the release note that introduced that gate now say what maintains those
types: edit them under `libs/wip-client/src/types/`, then run `npm test` in
`libs/wip-client`, where `tests/types-match-schemas.test.ts` compares them with
the committed specs field by field.

**Action:** none. Nothing an app sends or reads changed; only the words that
point a contributor at the file to edit.
