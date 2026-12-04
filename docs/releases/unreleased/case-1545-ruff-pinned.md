---
section: operational
cases: [1545]
---

### CI and a backend clone lint with the same pinned ruff

CI's lint job installed whatever ruff release was newest, and linted every
changed Python file in full. A new release could therefore fail a push on a
line nobody had changed, while the clone's older ruff stayed green. ruff is now
pinned to 0.17.6, the version CI was already running, in the lint job
(`.gitea/workflows/test.yaml`), the quality audit (`quality-audit.yaml`, and
`scripts/quality-audit.sh --install-deps`) and `scripts/setup-backend-agent.sh`.
The setup script now compares the installed ruff and radon with their pins,
not only whether they import, so a venv holding another version is updated
when the script runs.

**Action:** re-run `scripts/setup-backend-agent.sh` in each backend clone; it
moves the venv's ruff to 0.17.6. A later bump is deliberate: change every pin
together and fix what the new release finds.
