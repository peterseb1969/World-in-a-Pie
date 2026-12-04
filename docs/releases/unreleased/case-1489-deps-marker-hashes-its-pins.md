---
section: fixes
cases: [1489]
---

### `wip-test.sh` re-provisions on a pin or a recipe, not on a comment

The marker that gates a component's one-time test-dep setup held the checksum of
all of `constraints-api.txt`, and that file is prose around three pins: editing
a comment provisioned every component's deps again in every clone. The stamp now
covers the pin lines only, so a comment costs nothing and a changed pin still
provisions again. The gate reads the file rather than the variable, so a
`PIP_CONSTRAINT` left in the environment naming a file this tree does not have
no longer ends the run of a component that has no requirements of its own —
that branch had no install to fail at first, so the failed read took the script
down with it.

The stamp also records the install recipe (`_DEPS_RECIPE` at the top of the
setup block), so changing one of those pip commands reaches clones that already
provisioned. That gap kept a package added to the recipe out of every venv that
had run before it.

**Action:** the first `./scripts/wip-test.sh <component>` of each component in
an existing clone provisions once more, on the new stamp. Nothing to change in
any command, file or app.
