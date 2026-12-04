---
section: deployment
cases: [1500]
packages: [wip-deploy]
---

### `wip-deploy --log-level` reaches the services that read `WIP_LOG_LEVEL`

CASE-1405 named `WIP_LOG_LEVEL` as the level knob and recorded that the deployer
renders no such thing, so the knob was inert in every rendered install.
`install`, `render`, `validate` and `show-spec` now take
`--log-level DEBUG|INFO|WARNING|ERROR|CRITICAL`, and the value renders as
`WIP_LOG_LEVEL` into the seven services that call `wip_auth.configure_logging()`:
registry, def-store, template-store, document-store, reporting-sync,
ingest-gateway and auth-gateway. It is stored in the install's spec, so
`redeploy` and `rebuild` keep it.

**Action:** none — a level is needed only to quiet a service or to debug one.
Without the flag each service keeps its own default (INFO, or DEBUG where its
debug setting is on).
