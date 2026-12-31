---
section: fixes
cases: [1690]
packages: [wip-deploy]
---

### `wip-deploy nuke` refuses a copied or renamed install folder

An install's saved spec does not record its own folder. A copy of the folder
(for example `~/.wip-deploy/prod.old`, kept beside a new install) still names
the original's install, secret store and namespace. A scoped `nuke` of the copy
acted on the original:
- `--remove-secrets` deleted the original's secret store.
- On compose and dev, the teardown downed the original's compose project, and
  `--remove-data` removed its volumes.
- On k8s, when the original's cluster still answered, it deleted the
  original's workloads, or with `--remove-data` its namespace.

`nuke` now refuses such a folder before it removes anything, `--dry-run`
included, and names the install the spec belongs to. A folder is treated as a
copy when:
- without `--install-dir`, its spec names another install than `--name`;
- with `--install-dir`, the spec's install has its own folder under
  `~/.wip-deploy/`, or the secret store lies inside another install's folder.

An install made with `--install-dir` or a custom `--secrets-location` is still
removed.

**Action:** remove a leftover copy by deleting its folder, after checking that
nothing in its `secrets/` is still needed.
