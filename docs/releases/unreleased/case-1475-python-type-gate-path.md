---
section: operational
cases: [1475]
---

### The local type-gate path matches CI's, and the audit checks the trees the gate checks

`scripts/wip-test.sh <component>` ends a whole-suite run of a gated component
with `scripts/check-types.sh`, the mypy gate CI runs. It called the gate without
`--install`, so a venv holding another mypy hit the gate's version check, which
exits 2, and the wrapper read that as a failed run after the tests had passed.
The wrapper now passes `--install` as each CI gate job does: the pinned mypy
arrives first, and where it is already installed the step adds under a second.

Step 6 of `scripts/quality-audit.sh` kept its own list of source trees and had
drifted to eight; the gate holds ten, so `auth-gateway` and `deployer` were
never counted. It now loops `scripts/check-types.sh --list`, so the audit
covers what the gate covers, and an exit above 1 from the gate — another mypy
version, an unknown tree — stops the audit with the gate's own message instead
of counting as zero errors. The audit workflow installs the version the gate
pins, beside its radon pin.

Three texts drew the gate line where the wrapper does not: they said a run of
chosen tests skips the gate, and named `-k` beside a file. The split is on
paths. Any path argument — a file, a nodeid, or a directory, `tests/` or `tests`
alone — is a selection rather than the suite and skips the gate, while a `-k`/`-m`
selection carries no path and reaches it. The wrapper's header also never said
the run exits 1 on a type error after green tests. Corrected in
`scripts/wip-test.sh`, `docs/slash-commands/backend/wip-check.md` and the
CASE-1438 fragment, whose advice to install 2.4.0 by hand the wrapper and CI
now do themselves.

**Action:** none for apps or operators. A contributor running
`./scripts/quality-audit.sh` in a venv with another mypy is told which version
the gate wants and how to install it; `./scripts/wip-test.sh <component>`
installs it as part of a whole-suite run.
