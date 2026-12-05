---
section: new
cases: [1629]
packages: [wip-deploy]
---

### `wip-deploy recover-state` rebuilds a lost saved spec from the install's files

`wip-deploy recover-state --name <install>` reads the install folder (`docker-compose.yaml` or the k8s manifests, the key file, the Dex config, the namespace reservations), builds the spec they show, renders it in memory with the install's own secrets and compares the result with the files on disk. The flags it shares with `install` override what it read; a list flag replaces the list. It prints what it read and from where, and what the files cannot show (when the spec was made, how long applies wait, whether a Dex password was generated or supplied, disabled apps, and on k8s the TLS mode and the cluster: pass `--tls` and `--kube-context`). It never changes the running stack. With `--write` it writes `deployment.deployer-state`:

- when every rendered file matches;
- when files differ but every spec field the files show matches, only with `--accept-diff` as well: a deployer other than the one that wrote the files renders some lines differently;
- never when a spec field differs: it names the field and the value the files show.

Every render now also writes a `render-stamp` file into the install folder naming the deployer version and the checkout commit. `recover-state` names that commit when it differs from the one it runs from, since a render from the same checkout compares exactly.
