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
a word. When a saved spec cannot be read, the result says so.

**Action:** if you ran `nuke --remove-secrets` before and have not installed
under that name again, delete these files in `~/.wip-deploy/<install>/` where
they exist: `secrets.yaml`, `api-keys-secret.yaml`, `configmaps.yaml`, `.env`,
`config/keys/api-keys.json`, `config/auth/api-keys.json`,
`config/dex/config.yaml`, `config/garage/garage.toml`, and the files in
`config/files/`. Leave `deployment.deployer-state` and its copies: if you kept
the data, `redeploy` needs them to bring the install back.
