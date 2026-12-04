---
section: operational
cases: [1457]
---

### CI's changed-files gates take the whole push, not just its tip

The ruff, ShellCheck and bandit steps each diffed `HEAD~1`, so a push of several
commits linted only its last one: a finding introduced by an earlier commit of
that push reached `develop` unseen — while the complexity ratchet next to them
already compared the whole push, from the commit the branch was at before it
(`github.event.before`). All four gates now share one base, worked out once in a
`Lint base` step. A pull request, a new branch and a force push keep falling back
to the tip's parent, exactly as before.

The gate is **every** finding shellcheck reports, at any severity, except
SC2086 (unquoted expansion), which `.shellcheckrc` disables repo-wide until the
existing scripts are cleaned up.
`.shellcheckrc` carried `severity=warning`, which reads as "warnings and above",
but shellcheck takes only directives from an rc file and ignores a severity set
there — so the line never filtered anything, and info-level findings had been
failing lint all along. That is why `SC2016` already carries inline exemptions in
`scripts/`. Deleting the line changes no verdict; it only stops the file claiming
a rule it did not apply. A deliberate finding stays exempted where it stands,
with `# shellcheck disable=<id>` and the reason beside it; SC2086 is the one
finding exempted for the whole repo rather than in place.

**Action:** none required of an app or an operator. Someone whose push now fails
on a file changed earlier in the same push should fix the finding, or exempt it in
place with the reason — the same `HEAD~1` the gate used before is not a way to
skip it, since a push is now judged as the whole change it is.
