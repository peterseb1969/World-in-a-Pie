---
section: fixes
cases: [1569]
---

### The app pre-commit gate refuses a commit when this host's secrets are closed to the committing user

The `.githooks/pre-commit` gate the scaffold installs in every app collects this
host's secret values from every file under `~/.wip-deploy/*/secrets/` it can
read, plus each key file `.env` or `.claude/kb.json` names. A path it could not
read fell off that collection silently: so did every file behind a secrets
folder the committing user cannot open — wip-deploy chmods a secrets folder
`0700` when it writes one, so a folder left by a deploy run as another user is
that shape. The install folder above it is the same shape: wip-deploy writes
`~/.wip-deploy/<install>` `0700`, so a closed one hides the secrets folder
inside it from the listing too. Where nothing readable was left, the value check
had nothing to compare against, and the commit passed. CASE-1512 covers the
narrower shape: a file that was listed and then failed to open.

Paths that exist but cannot be read or searched are now counted — secret files
and secrets folders; an install folder is counted only when it cannot be
searched, since the gate traverses it to the fixed name `secrets`, not lists
it. The commit is refused when this host has such paths and none of its secret
files could be read, with the count named;
when some could be read, those are still checked and the count is printed as a
note. A host with no secret files at all passes, as it did.

A scaffold refresh replaces a `.githooks/pre-commit` that is still any earlier
shipped gate byte for byte, and says so.

**Action:** an app clone refreshes to the new gate. A commit refused with that
message means the install's secrets are closed to the committing user: open them
as their owner (`chmod 700 ~/.wip-deploy/<install>
~/.wip-deploy/<install>/secrets`, `chmod 600` the files) or commit as that user.
