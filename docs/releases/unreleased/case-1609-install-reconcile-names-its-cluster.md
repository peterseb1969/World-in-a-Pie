---
section: action-required
cases: [1609]
packages: [wip-deploy]
---

### `install --reconcile` over an unreadable k8s state must name the cluster

**wip-deploy.** A saved state the deployer cannot read is also the only place
such an install recorded which cluster it lives on, so `install --reconcile`
over one took the shell's current kubectl context and applied the whole install
there — the wrong-cluster path cluster recording was built to close. It now
refuses on a k8s target until `--kube-context <context> [--kubeconfig <path>]`
names the cluster, and records that cluster when it is given. The refusal names
where kubectl points now, so the operator can see what the run would have taken.

`--kube-context` and `--kubeconfig` are new on `install`. Over an install whose
state reads, the flag is refused: that install keeps its own record, and
`redeploy --kube-context` is the verb that re-pins one. A new install without
the flag still records the shell's current context.

**Action:** when re-specifying a k8s install whose saved state cannot be read,
name the cluster it lives on: `wip-deploy install --name <install> --reconcile
--kube-context <context> [--kubeconfig <path>]`.
