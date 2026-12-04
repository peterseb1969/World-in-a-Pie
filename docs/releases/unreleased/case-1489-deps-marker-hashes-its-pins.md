---
section: fixes
cases: [1489]
---

### `wip-test.sh` re-provisions on a pin, a requirements file or a recipe bump

The marker that gates a component's one-time test-dep setup held the checksum of
all of `constraints-api.txt`, and that file is prose around three pins: editing
a comment provisioned every component's deps again in every clone. The stamp now
covers the pin lines only, so a comment costs nothing and a changed pin still
provisions again. The gate reads the file rather than the variable, so a
`PIP_CONSTRAINT` left in the environment naming a file this tree does not have
no longer ends the run of a component that has no requirements of its own —
that branch had no install to fail at first, so the failed read took the script
down with it.

The stamp also covers the requirement lines of the requirements files each branch
installs from: a component with requirements reads its own `requirements.txt`
plus the registry's, whose requirements the wrapper installs into the same venv.
A dependency added to either provisions that component again in a clone which had
already run, instead of being skipped there and failing at collection. Last, the
stamp records the install recipe (`_DEPS_RECIPE` at the top of the setup block),
and bumping it is a step someone takes: a changed pip command reaches an existing
clone at the bump, so a package added to the recipe lands in every clone then,
rather than only in the venvs built after it.

**Action:** in a clone that already ran, the first `./scripts/wip-test.sh
<component>` re-does that component's one-time setup once, on the new stamp.
Nothing to change in any command, file or app.
