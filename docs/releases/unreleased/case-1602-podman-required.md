---
section: action-required
cases: [1602]
packages: [wip-deploy]
---

### wip-deploy's compose runtime is podman-compose by default, or docker compose on request

The deployer dropped the undocumented Docker fallback: the runtime is a
deliberate, recorded choice, not something a helper picks per call.
`wip-deploy install` drives `podman-compose` and refuses with "podman-compose
is required — install podman and podman-compose" when it is absent, before any
container work; `wip-deploy install --runtime docker` (CASE-1610) drives
`docker compose` (v2) instead. The choice is saved with the install, so every
later verb and every container-runtime call (the container listing and wipe,
the proxy reload, `export-ca`, the health supplement) drives the recorded
runtime, and a host with both runtimes never mixes them within one install.

The fallback misbehaved on the hosts it reached for: a host with podman
beside a real Docker and no podman-compose created containers with `docker
compose` but listed and removed them with podman, so an apply could fail
right after a successful start, a dev apply left docker's stale containers
behind, and a failed start could be recorded as "nothing changed". A
docker-only host ran its stack but `nuke` never removed its images and
networks (those removals were podman-only).

- **Action: an existing podman install needs nothing.** A Docker-only host
  runs wip-deploy with `wip-deploy install --runtime docker` (CASE-1610) —
  the runtime is recorded with the install and every later verb follows it —
  or installs podman and podman-compose (`apt install podman podman-compose`
  or `dnf install podman podman-compose`).
