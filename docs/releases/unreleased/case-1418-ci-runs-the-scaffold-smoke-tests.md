---
section: operational
cases: [1418]
---

### CI now runs the two bash smoke tests under `scripts/tests/`

`test-create-app-project.sh` and `test-setup-backend-agent.sh` are the only
"clone → run → assert" paths over the two setup scripts, and nothing ran them:
CI's scripts job collects pytest files, and these are bash. Wiring them in
immediately found one check of its own that had stopped matching any code — the
two scaffolds' podman label scan had drifted apart the moment a later change
wrapped the pipeline across lines — which is the drift the check exists to stop.

The backend smoke joins the `test-scripts` job; the app scaffold gets its own
job, because `create-app-project.sh` builds the packages apps vendor and needs
npm, `build` and a venv that imports `wip_mcp`. The app smoke pins its key file
through `WIP_API_KEY_FILE_OVERRIDE`, as the scaffold golden harness does, so it
no longer depends on the host having a WIP install.

Wiring it in paid for itself on the first run: the backend smoke's CASE-539
lockstep check had stopped matching any code (a later change wrapped the
pipeline across continuation lines), and behind it the two scaffolds really had
drifted apart — the app scaffold never gained the podman 5 form the backend one
has. The check now compares how the two parse the label string, not one
verbatim line.

**Action:** none.
