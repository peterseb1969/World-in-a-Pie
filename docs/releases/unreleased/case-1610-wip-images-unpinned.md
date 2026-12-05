---
section: action-required
cases: [1610]
packages: [wip-deploy]
---

### The WIP service images carry no fallback tag: an install without `--tag` pulls `latest`

The `registry`, `template-store`, `auth-gateway` and `mcp-server` manifests
pinned the image set `20260610a` as a fallback tag; the other WIP services
pinned none. An install without `--tag` therefore mixed that June set with
`latest` for the rest. The four pins are removed: without `--tag`, every WIP
service image resolves to `latest`, and the install fails at the pull when
no `latest` is published. The pinned versions of the infrastructure images
(MongoDB, PostgreSQL, NATS, Dex, Garage, Caddy) are unchanged.

The build workflow now also tags each multi-arch set it publishes as
`latest`, so `latest` names the newest complete set.

**Action:** install and redeploy with `--tag` naming a published image set.
An install saved without one moves those four services from `20260610a` to
`latest` on its next apply.
