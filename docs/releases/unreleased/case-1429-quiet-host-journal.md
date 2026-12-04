---
section: operational
cases: [1429]
packages: [wip-auth, wip-deploy]
---

### A quiet install no longer floods the host's journal

A podman machine running one dev stack and the test suites wrote 87,000 to
107,000 journal lines per 10 minutes. The 4 GB journal therefore rotated
within hours, and incidents were gone before anyone looked. Three sources are
fixed or made configurable:

- **Health probes are not logged when they succeed.** `wip_auth.configure_logging`,
  which every backend service calls, and the MCP server's HTTP transport drop
  successful `GET`/`HEAD` access lines for `/ready`, `/health` and `/livez`
  (the k8s liveness probe), bare or under `/api/<service>/`. A failing probe,
  a deeper path such as `/health/integrity`, and every other request are still
  logged.
- **Test containers log to a size-capped file, not the journal.**
  `scripts/wip-test.sh` starts its MongoDB, PostgreSQL and NATS with
  `--log-driver k8s-file` (`json-file` under docker) and `max-size=10m`.
  `podman logs` still works after a failed run. A container left from before,
  still logging to the journal, is created again on the next run.
- **Host settings come from a new script, `scripts/podman-machine-tune.sh`.**
  It sets the podman service to `--log-level=warn`; at a podman machine's
  default, `info`, every healthcheck wrote four lines. With `--journal-max SIZE` it also caps
  the journal. `--measure` reports the journal's lines per 10 minutes by
  source. It runs inside the podman machine on macOS, or on the Linux host.
  It writes the system unit's drop-in first, and the user unit's only when a
  systemd user manager answers, so a root or sudo shell no longer stops before
  the system drop-in.
- **The install says when the host is noisy.** A compose or dev install on a
  podman machine reads the podman service's log level (system and user unit)
  before it creates any container, and prints a note naming the script when
  the level is louder than `warn`, or a note that it could not read the level.
  It cannot set the level per container: a healthcheck copies the flags of
  the podman that created the container, which on a podman machine is the API
  service, never the client the install runs. It does not change the service
  either: that setting is the host's, shared by its other installs and
  containers. A Linux host running podman-compose locally gets podman's default,
  `warn`, and the install says nothing.

**Action:** run `scripts/podman-machine-tune.sh` once per podman host, then
restart the containers it lists as still logging at `info`. With the sources
above quiet, the default journal size keeps about two weeks, and no
`--journal-max` cap is needed; set one only where disk is short
(`docs/deploy/dev/README.md`, Prerequisites; `docs/deploy/podman/README.md`).
