---
section: fixes
cases: [1458]
---

### Both setup scaffolds find a running install under a home directory with a space

`scripts/setup-backend-agent.sh` and `scripts/create-app-project.sh` detect the
running WIP install from a live container's
`com.docker.compose.project.working_dir` label, and both ended the label value at
the first space. An install directory is by default `$HOME/.wip-deploy/<name>`, so
on a host whose home directory contains a space the value was cut at that space,
no longer named `.wip-deploy`, and the install went undetected. Both failed closed
rather than guessing: `create-app-project.sh` ended with the CASE-558 refusal and
needed `WIP_API_KEY_FILE_OVERRIDE` by hand, and `setup-backend-agent.sh` fell
through to its only-install fallback, which resolves one install and reports
"several installs" as soon as the host has more.

The part of the path before `.wip-deploy` cannot stop at a space: podman 5 prints
labels as `map[key:value …]` and separates the entries with spaces, which are
indistinguishable from a space inside a path. After `/.wip-deploy/` the value does
end at a delimiter — a comma (podman 6), a space (podman 5's next entry), or the
`]` that closes podman 5's map — and that is where the match stops. The backend had
taken the name off with `xargs basename`, which splits its input on whitespace and
would read one spaced path as two installs; it strips the directory with `sed`
instead.

**Action:** none. On such a host both scripts resolve the install on their own
again. `WIP_API_KEY_FILE_OVERRIDE` still works and still wins in both scripts;
`WIP_INSTALL` is read by `setup-backend-agent.sh` only.
