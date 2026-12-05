<p align="center">
  <img src="../../images/WIP_logo_blue_small.png" alt="World In a Pie" width="160">
</p>

# WIP on Docker — the compose path's alternative runtime

World-In-a-Pie's compose deployment is driven by **podman-compose** by default. **Docker is a supported alternative runtime**: `wip-deploy install --runtime docker` drives `docker compose` (the v2 plugin) instead. This guide covers what docker changes; the [podman quickstart](../podman/README.md) walks through the full single-host install, and every step there applies here apart from the runtime.

> **Supported host shapes** (CASE-1610): rootful `docker compose` v2 on **Linux** (docker-ce on servers and CI runners), and **Docker Desktop on macOS**. Rootless docker and Windows/WSL are **not** supported yet — they add port and volume-ownership edge cases this pass did not test. The k8s target is unaffected: it drives the cluster, not a local runtime, and refuses `--runtime`.

---

## Prerequisites

| Requirement | Notes |
|---|---|
| A single host, **amd64 or arm64** | Linux with docker-ce, or macOS with Docker Desktop. ~4 GB free RAM. |
| **docker** + the **compose v2 plugin** | `docker compose version` should print a v2 version. The deployer drives `docker compose` under the hood. |
| **git** and **Python 3.11+** | To fetch the repo and run the `wip-deploy` CLI. |

> **Make sure docker is actually running before you install.** Confirm with `docker info` (on macOS: start Docker Desktop first).

---

## Install on docker

The one difference from the podman install is `--runtime docker`:

```bash
wip-deploy install --target compose --runtime docker \
  --hostname wip.localhost --preset standard \
  --registry ghcr.io/peterseb1969 --tag <image-set>
```

The compose target pulls pre-built images, so `--registry` is required, as on
podman. `--tag` names the image set; without it every WIP image resolves to
`latest`, and the install fails at the pull when no `latest` is published. The
[podman quickstart](../podman/README.md) names the recommended multi-arch
image set and how to list the published ones.

The runtime is **recorded with the install** (in its saved `deployment.deployer-state`, as `spec.runtime`). Every later verb — `redeploy`, `status`, `stop`, `start`, `rebuild`, `restart`, `up`, `remove-app`, `nuke`, `export-ca` — drives the recorded runtime, so a host with both podman and docker installed never mixes them within one install. An existing install's runtime does not change: `install` refuses another `--runtime` for it, `--reconcile` included, because the old runtime's containers and volumes would stay behind where no verb reaches them. To move an install to the other runtime, remove it with `wip-deploy nuke --name <install>` (it acts on the recorded runtime) and install it again with the new `--runtime`; its data does not move with it.

An install saved before the runtime field existed is read as **podman** — the only runtime it could have been made with.

---

## What differs from podman

- **No podman-machine tuning.** The journal-cap and log-level tune (`scripts/podman-machine-tune.sh`) is a podman-machine concern; the deployer skips its healthcheck log note on a docker install. Docker's log driver and size are daemon settings, set on the host if you want them capped.
- **GHCR credentials live in `~/.docker/config.json`.** The deployer does not manage registry login on either runtime; a private image pull uses whatever credentials your docker already holds (`docker login ghcr.io`). Podman keeps its own in `~/.config/containers/auth.json`.
- **`nuke --purge-all` sweeps every runtime on the host.** It is host-wide, so it removes `wip-*` containers and networks from both podman and docker when both are installed, and their volumes with `--remove-data` and images with `--remove-images`. The **pod** sweep is podman's — docker has no pods, so a docker-only host has none to remove.
- **Container naming, listing, healthchecks and the stale-container wipe are the same.** Both compose tools set the `com.docker.compose.project` label the deployer filters on, and containers get explicit names.

---

## Keeping it tested

A docker lane runs in CI (`.github/workflows/docker-lane.yaml`, weekly and on demand): a rootful docker on a GitHub-hosted Ubuntu runner installs a minimal stack with `--runtime docker`, reads it back with `status`, and tears it down with `nuke`. It installs the image set a manual run's `tag` input names, else `latest`. Docker Desktop cannot run in hosted CI, so it gets a **periodic manual check**: on a Mac with Docker Desktop, run the install above, confirm `wip-deploy status --name <install>` shows the services healthy through `docker compose ps`, then `wip-deploy nuke --name <install> --remove-data --yes`.
