---
section: fixes
cases: [1651]
packages: [wip-deploy]
---

### `wip-deploy user remove` deletes the user's password everywhere it is kept

Two cases left a removed Dex user's password behind:

- **A failed apply.** When the apply failed after it had already changed the
  install, the spec was saved without the user, but the password secret
  stayed in the secret store.
- **k8s.** The live `wip-secrets` kept the password after any remove.

Either way, adding the user again could stop on secret drift, and the
remedy that refusal named, `wip-deploy secrets pull`, restored the old
password. The secrets now go whenever the spec without the user is saved,
and on k8s they are also removed from the live Secret. A cluster that
refuses that change gets a warning naming the `kubectl patch` that removes
the value. The same applies to `wip-deploy api-key remove`.

**Action:** none.
