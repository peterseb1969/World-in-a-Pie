---
section: fixes
cases: [1458]
---

### Both setup scaffolds find a running install under a home directory with a space

`scripts/setup-backend-agent.sh` and `scripts/create-app-project.sh` detect the
running WIP install from a live container's
`com.docker.compose.project.working_dir` label, and both ended the label value at
the first space. An install directory is always `$HOME/.wip-deploy/<name>`, so on a
host whose home directory contains a space — a macOS `/Users/first last` account is
the ordinary way to meet this — the path was cut down to `/Users/first`, stopped
matching `.wip-deploy`, and the install went undetected. Both failed closed rather
than guessing: `create-app-project.sh` ended with the CASE-558 refusal and needed
`WIP_API_KEY_FILE_OVERRIDE` by hand, and `setup-backend-agent.sh` fell through to
its only-install fallback, which resolves one install and reports "several installs"
as soon as the host has more.

No delimiter can end that value in general: podman 5 prints labels as
`map[key:value …]` and separates the entries with spaces, which are
indistinguishable from a space inside a path. The match therefore ends where an
install directory always ends — at the install name, which follows the deployer's
`^[a-z][a-z0-9-]*$` and can never contain a space. The backend had taken the name
off with `xargs basename`, which splits its input on whitespace and would read one
spaced path as two installs; it strips the directory with `sed` instead.

**Action:** none. On such a host both scripts resolve the install on their own
again; `WIP_INSTALL` and `WIP_API_KEY_FILE_OVERRIDE` still work and still win.
