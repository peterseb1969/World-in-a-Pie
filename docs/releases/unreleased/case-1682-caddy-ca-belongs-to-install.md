---
section: fixes
cases: [1682]
packages: [wip-deploy]
---

### The deployer trusts a Caddy CA only from its own install's container

On a `tls: internal` install, the deployer reads the install's Caddy CA and
verifies against it before it sends the master key to the install. These are
the pre-apply checks of `install` and the mutation verbs, `add-app`'s and
`rotate-key`'s key checks, and `verify --security --live`. It read the CA
from any running container named `<install>_wip-caddy`, including one left
over from an earlier install of the same name or made by hand. It now reads
it only from a container that mounts this install's own Caddyfile, as
`wip-deploy export-ca` already did. Any other container is reported as no
trust anchor ("does not serve this install"), and the key is not sent.
