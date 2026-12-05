---
section: action-required
cases: [1602]
packages: [wip-deploy]
---

### wip-deploy requires podman and podman-compose

The deployer no longer falls back to Docker. `wip-deploy install`, `nuke`,
`status` and the compose-driving verbs need `podman-compose` and refuse with
"podman-compose is required — install podman and podman-compose" when it is
absent, before any container work; every container-runtime call (the
container listing and wipe, the proxy reload, `export-ca`, the health
supplement) drives `podman`, and says podman is not on PATH when it is
absent.

The fallback misbehaved on the hosts it reached for: a host with podman
beside a real Docker and no podman-compose created containers with `docker
compose` but listed and removed them with podman, so an apply could fail
right after a successful start, a dev apply left docker's stale containers
behind, and a failed start could be recorded as "nothing changed". A
docker-only host ran its stack but `nuke` never removed its images and
networks (those removals were podman-only).

- **Action: a Docker-only host must install podman and podman-compose**
  (e.g. `apt install podman podman-compose` or `dnf install podman
  podman-compose`) before the next `wip-deploy` run. Containers Docker
  created are neither reused nor removed by wip-deploy; tear them down with
  your own `docker compose down` or `docker` tooling.