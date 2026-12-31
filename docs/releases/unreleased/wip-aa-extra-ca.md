---
section: new
---

### AuthorAssist can trust an extra CA

AuthorAssist takes the operator's `secrets/extra-ca` as `NODE_EXTRA_CA_CERTS`,
like wip-kb and React Console, so its AI models can be reached at an internal
endpoint with a private certificate. Without the secret nothing changes.

**Action:** on an install that already has `secrets/extra-ca`, the next apply
that includes AuthorAssist restarts it and it trusts those certificates.
