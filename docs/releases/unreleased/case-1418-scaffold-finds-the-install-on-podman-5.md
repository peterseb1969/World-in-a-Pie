---
section: fixes
cases: [1418]
---

### `create-app-project.sh` finds the running install on a podman 5 host too

The scaffold resolves the app's API key file from the compose labels of a
running WIP container, parsing `com.docker.compose.project.working_dir` out of
the printed `{{.Labels}}` string — the fix for podman 6, which prints that field
as a comma-joined `key=value` string where `{{index}}` answered empty. It only
matched podman 6's form. On podman 5, which prints `map[key:value …]`, the scan
found nothing, so `create-app-project.sh` stopped with the CASE-558 refusal
("no (single) running WIP install detected") and every create needed
`WIP_API_KEY_FILE_OVERRIDE` by hand.

The scan now accepts both separators and drops the map's trailing bracket, the
way `setup-backend-agent.sh` already did since the multi-install change.

**Action:** none. On a podman 5 host, `scripts/create-app-project.sh <dir>`
resolves the install on its own again; the override still works and still wins.
