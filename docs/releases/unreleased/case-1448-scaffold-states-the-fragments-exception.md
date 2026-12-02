---
section: fixes
cases: [1448]
---

### A scaffolded backend clone is now told which release file it may correct

The agent instructions a backend clone renders stated the fragments rule as a
flat ban — *never edit a shared release file* — which contradicted what
`docs/releases/unreleased/README.md` allows: the `000-pre-fragments-*.md` files
carry the note the next release ships, so a statement in them the platform has
since reversed is corrected where it stands, one correction per commit, naming
the case. The rendered instruction names that exception, so an agent correcting
the pre-fragments note follows the rule instead of breaking it. A clone
scaffolded before this keeps its copy until `setup-backend-agent.sh` runs again,
which regenerates `CLAUDE.md`.

The two other copies of the rule now say the same thing: the script's module
docstring carries the exception, and the README no longer claims a correction
cannot conflict on rebase — it removes the append conflict, and two lanes
correcting one entry still overlap, the one that rebases second resolving it.
The README states the rule that a change altering a documented rule corrects, in
the same commit, the unreleased fragments that state it.
