---
section: operational
cases: [1438, 1459]
---

### CI type-checks wip-auth, the eight services and the deployer, and a type error fails the push

The repo configured mypy (`pyproject.toml`, `[tool.mypy]`) but no gate ran it,
so type errors collected on develop unnoticed: 42 across wip-auth and five
services, one of them a real crash (a cross-field template rule whose `type`
was a list raised `TypeError` in document-store's rule evaluation and failed
the request; a write resolves a stored template, whose rule type template-store
checks against its rule-type enum, so what reached the crash was a candidate
definition sent to `POST /validation/validate-candidate` — instead of being
refused per document like any rule the validator cannot evaluate), and 45
in the deployer. They are cleared, and the source trees of wip-auth, registry,
def-store, template-store, document-store, reporting-sync, ingest-gateway,
mcp-server, auth-gateway and the deployer are now held at zero errors.

`scripts/check-types.sh <name>` is the gate: the repo's mypy config and mypy
pinned to 2.4.0, since the gate compares output and a mypy release changes what
it reports. Each of those components' CI jobs runs it after installing the
component's requirements, so calls into wip-auth are checked against the
library in the same checkout. `scripts/wip-test.sh <component>` runs it after a
whole-suite run of a gated component, installing that mypy first as CI's job
does, so a green local run is green in CI; a run given a path argument — a
file, a nodeid, or a directory, `tests/` or `tests` alone — skips it, and a
`-k` selection with no path does not. `./scripts/check-types.sh --list` names
the gated trees.

**Action:** none for operators. `scripts/wip-test.sh` and the CI jobs install
that mypy; running `scripts/check-types.sh` on its own names the version it
found and how to install the pinned one.
