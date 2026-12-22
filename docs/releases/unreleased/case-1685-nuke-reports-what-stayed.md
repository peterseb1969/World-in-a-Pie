---
section: fixes
cases: [1685]
packages: [wip-deploy]
---

### `wip-deploy nuke` says which volumes and secrets it left behind

On k8s, `nuke --remove-data` said nothing about a persistent volume it could
not delete, and when the volumes could not be listed at all it read as if
there were none. The data was still there. Its summary now names each volume
that stayed, with kubectl's reason and the command that removes it. When the
listing fails, in a dry run too, it says the volumes were not checked, why,
and how to list them.

`--remove-secrets`, on every target, reported the secrets directory as
removed even when it could not be deleted. It is now listed as not removed.

`nuke --purge-all` treated a container runtime that did not answer (docker
installed but not running, for example) as one with nothing on it. It now
says what it could not check on that runtime and why. With `--remove-data`
it keeps the saved spec of that runtime's installs, whose volumes are still
there.

**Action:** if you ran `nuke --remove-data` on k8s with an earlier deployer,
check `kubectl get pv` for volumes in `Released` state whose claim names the
removed namespace.
