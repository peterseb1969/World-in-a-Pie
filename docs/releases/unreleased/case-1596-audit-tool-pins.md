---
section: operational
cases: [1596]
---

### Setup and the quality audit pin the tools their gates read

Three guards in the dev scripts did not work as written:

- `scripts/setup-backend-agent.sh` compared the installed ruff and radon
  versions with a Python `assert`, which `PYTHONOPTIMIZE` strips: the check
  passed whenever the modules imported, so a venv holding another version was
  never corrected. The check is now an explicit exit, and it covers mypy too:
  setup installs `mypy==2.4.0`, the version the type gate
  (`scripts/check-types.sh`) runs, instead of whatever pip picks newest.
- `scripts/quality-audit.sh --install-deps` installed the newest mypy, and
  its missing-tools hint said the same; both now name `mypy==2.4.0`, the
  gate's pin. Step 6 refuses a tree checked by another mypy, so after a fresh
  setup the audit stopped there unless pip's newest mypy happened to match
  the pin.
- Step 6 looped over the output of `check-types.sh --list` without checking
  it: a failed or empty list checked no tree at all, and the audit reported
  "mypy: 0 errors". A failed or empty list now fails the audit with its own
  message.

**Action:** re-run `scripts/setup-backend-agent.sh` in backend clones; a venv
holding another ruff, radon or mypy is updated to the pins.
