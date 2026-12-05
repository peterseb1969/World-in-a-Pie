---
section: new
cases: [1610]
packages: [wip-deploy]
---

### Docker is a supported runtime for the compose path

`wip-deploy install --runtime docker` drives `docker compose` (the v2 plugin)
instead of podman-compose. The runtime is recorded with the install
(`spec.runtime`), and the install's compose verbs — `redeploy`, `status`,
`stop`, `start`, `rebuild`, `restart`, `up`, the app and module mutations,
and the scoped `nuke` and `export-ca` — drive that recorded runtime, so a
host with both podman and docker installed never mixes them within one
install. An existing install's runtime does not change: `install` refuses
another `--runtime` for it, `--reconcile` included; remove it with `nuke`
first. (`nuke --purge-all` is host-wide by design: it sweeps every runtime
on the host, and its pod sweep is podman's, since docker has no pods.)

Supported host shapes: rootful `docker compose` on Linux and Docker Desktop
on macOS. Rootless docker and Windows/WSL are not supported yet, and the k8s
target refuses `--runtime` — it drives the cluster, not a local runtime. An
install saved before the runtime field existed is read as podman, the only
runtime it could have been made with.

A docker lane runs in CI (`.github/workflows/docker-lane.yaml`, weekly and on
demand): a rootful-docker Ubuntu runner installs a minimal stack with
`--runtime docker`, reads it back with `status`, and tears it down with
`nuke`, so the support stays tested. It installs the image set a manual
run's `tag` input names, else `latest`. Docker Desktop cannot run in hosted CI
and gets a documented periodic manual check (`docs/deploy/docker/README.md`).

**Action:** to run on docker, install with `--runtime docker`. An existing
podman install needs nothing.
