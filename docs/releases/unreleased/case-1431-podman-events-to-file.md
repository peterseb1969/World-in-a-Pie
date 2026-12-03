---
section: operational
cases: [1431]
---

### The podman tune script also takes podman's events and container logs out of the journal

Every container healthcheck run makes podman write a `health_status` event to the host journal, whatever the log level. One dev stack's checks wrote about 1,000 such lines per 10 minutes, about a third of a quiet podman machine's journal. `scripts/podman-machine-tune.sh` now also writes `/etc/containers/containers.conf.d/wip-events.conf`. It sets `events_logger = "file"`, rotated at 10 MB under `/run`, which is in memory and costs no disk writes. `podman events` reads that file from then on, so it keeps less history than the journal did.

It also writes `/etc/containers/containers.conf.d/wip-log-driver.conf`, which makes a size-capped file the default log driver for every container created without its own (`log_driver = "k8s-file"`, 10 MB per container). It overrides the podman machine's vendor default, `journald`. `podman logs` reads the file as before. This covers the WIP installs' containers once they are created again, and every container that names no driver. One example is the service containers of a CI job (MongoDB, NATS, PostgreSQL): they wrote about 32,000 journal lines in 90 seconds of a run. A Gitea runner ignores `--log-driver` in a workflow service's options unless it runs privileged, so podman's default is the only place to set it. A runner's own job containers are moved by the runner's `container.options` (`docs/design/ci-local-runner.md`).

The script's other settings are unchanged.

**Action:** run `scripts/podman-machine-tune.sh` again on each podman host. The events setting applies to the next podman command. The log driver applies to containers created from then on; an install's running containers keep the journal until it is redeployed or they are recreated.
