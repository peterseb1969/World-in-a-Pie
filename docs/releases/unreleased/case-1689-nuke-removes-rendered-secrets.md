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
compose and dev. They now go too, with `--purge-all` as well. The result and
`--dry-run` list them, and one that cannot be deleted is named.

`nuke --purge-all --remove-secrets` also removes a secrets directory an
install's saved spec places outside its folder. It left that one behind without
a word. It names every secrets directory before it asks, and says when a saved
spec and its copies cannot tell where one is.

On compose and dev, `--remove-secrets` without `--remove-data` keeps the
databases and deletes the last copy of their passwords on the host. `nuke` now
warns of that before it asks; with `--yes` it prints the warning and goes on.

**Action:** if you ran `nuke --remove-secrets --remove-data` before and have not
installed or redeployed under that name since, delete these files in the install
folder (`~/.wip-deploy/<install>/` by default) where they exist: `secrets.yaml`,
`api-keys-secret.yaml`, `configmaps.yaml`, `.env`, `config/keys/api-keys.json`,
`config/auth/api-keys.json`, `config/dex/config.yaml`,
`config/garage/garage.toml`, and the files in `config/files/`.

If you kept the data, do not delete them yet. On compose and dev, `.env` can be
the last copy of the database passwords that data was set up with, and
`redeploy` stops when the secrets directory lacks a password the saved spec has
a fingerprint of. Leave `deployment.deployer-state` and its copies too.
