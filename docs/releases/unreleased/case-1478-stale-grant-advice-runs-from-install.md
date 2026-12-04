---
section: fixes
cases: [1478]
packages: [wip-deploy]
---

### The stale-grant advice is complete where `install` fails, and ordered as run

A validation failure that spells its fixes with `--name <install>` has to say
what to pass when the install lives elsewhere: `add-app` has printed that line
since CASE-1446, but `install` — the verb that builds the very spec it then
validates — printed none, so the directory it was pointed at went unmentioned
while the commands it printed resolve to `~/.wip-deploy/<install>/`. It prints
the line now. `render` prints none: it writes a preview tree and refuses a
directory that holds a live install, so it has no install home to name.

Two rough edges in the advice itself. The dev checkout on the re-add
(`--app-source`) and the directory in that correction line are paths the operator
chose, and were pasted in unquoted: a path containing a space came out as a
command the shell cuts in two. Both are quoted now, so each prints as one
argument. And when the app holds namespaces on the install, the refusal named
the `app-namespace list` capture last — after the remove-and-re-add that drops
the reference the capture reads. It leads the sequence now, as CASE-1424's note
has it.

**Action:** none. Nothing is granted, revoked or refused that was not before;
only the commands an operator is told to type, and the order they are listed in.
