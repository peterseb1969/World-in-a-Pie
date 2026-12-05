---
section: fixes
cases: [1591]
packages: [wip-deploy]
---

### Three wip-deploy hints that now lead somewhere

`validate-manifest` refused an operator-supplied secret that is an app's own
key's bcrypt companion (`app-<name>-api-key.bcrypt`) and told the author to
read it without `supplied_by: operator`. The app manifest admits its own
derived key by name and not the companion, so an author who followed that
advice met a second refusal. Only the key itself is told to read it
deployer-supplied now; the companion gets the rename hint.

A dev install that binds an app both to a checkout and to its published image
was refused with `remove-app` followed by a bare `add-app --app-from-registry`
— and `remove-app` drops the whole app reference while `add-app` puts back
only what it is given. The refusal now fills the sequence in from the install's
own values, the way the stale-grant refusal has: the opt-in, `--privileged`
where the app holds the install's master key, and the image tag the install
pinned, and it says what the removal takes with it.

The stale-grant advice printed `--tag <tag>` unquoted, so a tag with a space
in it came out as two arguments and the command it named would not have run.
It is quoted now, as the checkout path on the same line has been since
CASE-1478.

**Action:** none. Nothing is granted, revoked or refused that was not before;
only the commands and the hint these refusals print.