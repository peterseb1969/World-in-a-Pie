---
section: operational
cases: [1431]
---

### The podman tune script also takes podman's events out of the journal

Every container healthcheck run makes podman write a `health_status` event to the host journal, whatever the log level. One dev stack's checks wrote about 1,000 such lines per 10 minutes, about a third of a quiet podman machine's journal. `scripts/podman-machine-tune.sh` now also writes `/etc/containers/containers.conf.d/wip-events.conf`. It sets `events_logger = "file"`, rotated at 10 MB under `/run`, which is in memory and costs no disk writes. `podman events` reads that file from then on, so it keeps less history than the journal did.

The script's other settings are unchanged.

A Gitea runner on the same host also writes to the journal: about half of a day's lines came from CI job containers. `docs/deploy/podman/README.md` and `docs/design/ci-local-runner.md` show the runner option that moves them to a capped file.

**Action:** run `scripts/podman-machine-tune.sh` again on each podman host. It takes effect for the next podman command; no restart is needed.
