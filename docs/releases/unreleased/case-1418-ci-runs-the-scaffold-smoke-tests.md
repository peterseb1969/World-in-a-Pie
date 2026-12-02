---
section: operational
cases: [1418]
---

### CI now runs the two bash smoke tests under `scripts/tests/`

`test-create-app-project.sh` and `test-setup-backend-agent.sh` are the only
"clone → run → assert" paths over the two setup scripts, and nothing ran them:
CI's scripts job collects pytest files, and these are bash.

The backend smoke joins the `test-scripts` job; the app scaffold gets its own
job, because `create-app-project.sh` builds the packages apps vendor and needs
npm, `build` and a venv that imports `wip_mcp`. Both smokes pin their key file
through `WIP_API_KEY_FILE_OVERRIDE`, as the scaffold golden harness does, so
neither depends on the host having a WIP install — wired in, the backend one
failed 20 of its 37 checks on a runner with no install to find a key in. The app
job checks out the full history (`fetch-depth: 0`): a library's version counts the
commits that touch it, `lib_artifacts.py` refuses a shallow clone rather than
count wrong, and at depth 1 that job failed 25 of its 40 checks.

Wiring it in paid for itself on the first run: the backend smoke's CASE-539
lockstep check had stopped matching any code (a later change wrapped the
pipeline across continuation lines), and behind it the two scaffolds really had
drifted apart — the app scaffold never gained the podman 5 form the backend one
has. The check now compares how the two parse the label string, not one
verbatim line.

**Action:** none.
