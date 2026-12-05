---
section: action-required
cases: [1566]
packages: [wip-deploy]
---

### Saved state from an earlier release is no longer upgraded

**wip-deploy.** The deployer reads only the current saved-state format (6).
It used to upgrade an older `deployment.deployer-state` on load, one format
at a time. Every install last applied by an earlier deployer, v2.1.0 included
(format 1), is now refused by the verbs that act on its saved spec
(`redeploy`, `add-app`, `status --diff`, …), naming the format it carries.
`install` over such an install aborts until it is re-specified. `nuke` goes
on without the saved spec on compose (the secret store is the default for the
install's name unless `--secrets-location` is given). On k8s it stops and
names the namespace to delete with kubectl.

**Registry.** A namespace deletion's lock is its journal's only by the stamp
the deletion writes on it. A lock taken before locks were stamped is not read
as its journal's: `resume-delete` of that journal answers 409. A deletion
journal stored without the namespace's id no longer loads.

**Action:**

- Before upgrading the Registry, finish every stopped namespace deletion on
  the release that started it: check `GET /api/registry/namespaces/{prefix}/deletion-status`
  and run `resume-delete` there.
- After upgrading the deployer, re-specify each install once: `wip-deploy
  install --name <install> --reconcile` with the flags it was installed with.
  The old `~/.wip-deploy/<install>/deployment.deployer-state` holds the spec
  it was last applied with. On k8s a state this deployer cannot read is also
  the only place the install's cluster was recorded, so the run refuses until
  `--kube-context <context> [--kubeconfig <path>]` names the cluster it lives
  on.
