---
section: fixes
cases: [1689]
packages: [wip-deploy]
---

### `nuke --remove-secrets` also deletes the rendered files that hold secrets

`nuke --remove-secrets` deleted the secrets directory and left the files
rendered from it in the install folder, with the same passwords and keys:
`secrets.yaml`, `api-keys-secret.yaml` and `configmaps.yaml` on k8s; `.env`, the
API-key file, Dex's and Garage's configs and the operator's secret files on
compose and dev. They now go too, with `--purge-all` as well. The result counts
them, `--dry-run` includes them, and one that cannot be deleted is named.

**Action:** if you ran `nuke --remove-secrets` before, delete what is left of
that install's folder under `~/.wip-deploy/`.
