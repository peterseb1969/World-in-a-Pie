---
section: new
cases: [1629, 1684]
packages: [wip-deploy]
---

### `wip-deploy recover-state` rebuilds a lost saved spec from the install's files

`wip-deploy recover-state --name <install>` reads the install folder (`docker-compose.yaml` or the k8s manifests, the key file, the Dex config, the namespace reservations), builds the spec they show, renders it in memory with the install's own secrets and compares the result with the files on disk. The flags it shares with `install` override what it read; a list flag replaces the list. It prints what it read and from where, and what the files cannot show (when the spec was made, how long applies wait, whether a Dex password was generated or supplied, disabled apps). On k8s it finds the install's cluster: the one whose namespace runs the files' workloads, searched for in every context of every kubeconfig in `$KUBECONFIG`, `~/.kube/config` and `~/.kube/`. The shell's current context gets no preference; no match or several is refused, and so is a `--kube-context` whose cluster does not run them. From that cluster it reads the TLS mode (a certificate issued by itself for the hostname is `self-signed`, any other `external`) and which of the files' cluster ranges are node, pod and Service ranges. It never changes the running stack. `--diff-dir <folder>` writes the complete diff of every differing file there, readable by you only, since the files hold secret values. With `--write` it writes `deployment.deployer-state`:

- when every rendered file matches;
- when files differ but every spec field the files show matches, only with `--accept-diff` as well: a deployer other than the one that wrote the files renders some lines differently;
- never when a spec field differs: it names the field and the value the files show. On k8s the cluster ranges the files' app-edge policy excludes count as a field, so a candidate that leaves one out is refused even with `--accept-diff` (pass `--cluster-cidr` for a range the cluster cannot place);
- never on k8s while the TLS mode could not be read from the cluster and `--tls` was not passed.

A Dex connector's secret is in the rendered Dex config in plaintext, and stays out of the recovered spec: `clientSecret` and `bindPW` are recognised by name, any other key by the value the store holds as `dex-connector-<id>`. When the store holds that secret and not exactly one config key has its value, recovery is refused. A connector with neither named key and nothing in the store may have no secret, or one under a key only the lost spec named: a dry run says so, and `--write` needs `--secretless-connector <id>` to confirm it has none. No secret value is printed: connector settings are listed by name only, and a differing file that holds any of the install's secrets is named without its lines (`--diff-dir` writes them).

Every render now also writes a `render-stamp` file into the install folder naming the deployer version and the checkout commit. `recover-state` names that commit when it differs from the one it runs from, since a render from the same checkout compares exactly.
