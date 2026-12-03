---
section: fixes
cases: [1477]
---

### Both setup scaffolds read a whole install directory name from a running container

`scripts/setup-backend-agent.sh` and `scripts/create-app-project.sh` take the
running install's directory from a live container's
`com.docker.compose.project.working_dir` label. The match ended that directory where
the deployer's `--name` rule ends a name (`^[a-z][a-z0-9-]*$`), but `--install-dir`
takes any path and is not bound by it: an install at `~/.wip-deploy/wip_old` read
as `~/.wip-deploy/wip`. Where that truncated directory exists and holds
`secrets/api-key`, `create-app-project.sh` wrote that other install's key path into
the app's `.mcp.json` and `setup-backend-agent.sh` took that other install's name;
both logged the path they resolved, so the line read like an ordinary detection.
The match now ends at the first `,`, space or `]` after `/.wip-deploy/`, so a
basename containing none of those is taken whole; a last path component with a
space or a comma in it is still cut there.

**Action:** if you installed with `--install-dir` and the last path component is not
a name `--name` would accept, a pre-fix run may have recorded the wrong install —
and a plain re-run keeps it: `create-app-project.sh` preserves a readable
`WIP_API_KEY_FILE` already in the app's `.mcp.json`, and `setup-backend-agent.sh`
re-reads the install bound in `.claude/wip-install`, both ahead of any detection.
Check `WIP_API_KEY_FILE` in the app's `.mcp.json`. If it names another install,
re-run with `WIP_API_KEY_FILE_OVERRIDE=$HOME/.wip-deploy/<your install>/secrets/api-key`,
which both scaffolds read first (and which re-binds the backend clone when the path
is under `~/.wip-deploy/`).
