---
section: deployment
cases: [1437]
packages: [wip-deploy]
---

### The service images install FastAPI and pydantic at pinned versions

Registry, def-store, template-store, document-store and reporting-sync now
build under the repo's `constraints-api.txt`: FastAPI 0.162.2, pydantic
2.14.3 and pydantic-core 2.50.4, and CI's tests of these five services
install the same versions, as do the local runs of `./scripts/wip-test.sh`.
Previously each image took whatever release was newest when it was built,
so images built on different days ran different versions; three of the
five ran FastAPI 0.146.0. An image built before this change serves the
document its own FastAPI emits. The committed side is what is checked:
each service's spec gate rebuilds its OpenAPI document in process at the
pinned versions and compares it with `schemas/`, and that gate passes for
all five services.

A dev install picks this up on its next render: `wip-deploy redeploy` copies
the file into each service's build context, and `wip-deploy rebuild <svc>`
builds on it. To build one of these images by hand, put `constraints-api.txt`
in the build context, or the build fails on its `COPY`.
