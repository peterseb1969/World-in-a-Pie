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

The same held for a renamed leftover of `nuke --remove-data`, which keeps the
compose file and its pinned project.

Every save of an install's state now records the folder it was written to.
`nuke` refuses a folder whose state records another one: a copy, or an
install moved since its last save (move it back, or delete the copy). A state
saved by an earlier deployer gets the record at its next save.

`nuke` also refuses, before it removes anything, `--dry-run` included, and
naming the install the folder's files belong to (the saved spec, or without
one the compose file's `name:`), when:
- without `--install-dir`, they name another install than `--name`;
- with `--install-dir` and a state saved before the record, another folder
  under `~/.wip-deploy/` holds that install;
- in both, the secret store lies inside another install's folder, at any
  depth;
- the compose file cannot be read.

When two folders hold the same install, the refusal names both and advises
deleting neither until you know which one the running install uses.

An install made with `--install-dir` or a custom `--secrets-location` is still
removed.

**Action:** remove a leftover copy by deleting its folder, after checking that
nothing in its `secrets/` is still needed.
