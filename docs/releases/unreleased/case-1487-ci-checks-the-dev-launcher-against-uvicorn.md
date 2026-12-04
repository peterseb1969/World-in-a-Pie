---
section: operational
cases: [1487]
---

### CI checks the dev uvicorn launcher against uvicorn, and its respawn tests run

`test-deployer` installed the deployer and pytest, then ran the mypy gate over
`deployer/src`. That tree holds `dev_runtime/uvicorn_respawn.py`, the dev
launcher that restarts a uvicorn worker which died on its own. uvicorn is not a
deployer dependency — the deployer never imports it, the dev render copies the
launcher's text into the install — so with uvicorn absent the root mypy config's
`ignore_missing_imports = true` turned `from uvicorn.supervisors import
ChangeReload` into `Any`, and the gate checked that subclass against nothing.

The job now installs `uvicorn[standard]>=0.27.0`, the spec six of the seven
services that declare uvicorn use, so the gate reads the real supervisor.
`[standard]` brings watchfiles, which `tests/unit/test_uvicorn_respawn.py`
importorskips: its two respawn tests, a few seconds each, run on CI instead of
skipping. The job also exports `PIP_CONSTRAINT=constraints-api.txt`, as
`test-services` and `test-reporting-sync` already do — the deployer's range
admits any later pydantic 2.x, and without the pin a pydantic release could
redden this job on a push that touched no deployer file.

**Action:** none.
