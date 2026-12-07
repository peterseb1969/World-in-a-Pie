---
section: deployment
cases: [1672]
packages: [wip-deploy]
---

### A one-app k8s roll removes the app's old workload when its kind changes

On k8s an app that declares storage runs as a StatefulSet, and one without
as a Deployment. When a manifest change flipped the kind, the one-app verbs
(`add-app` on an enabled app, `app-deploy`) created the new workload and left
the old one running, behind the same Service, until a full `wip-deploy
redeploy` pruned it. The scoped apply now deletes the service's workload of
the other kind after applying the new one. The service may have no ready pod
until the new one is ready, as on a full redeploy. Volume claims stay, as on
every apply.

**Action:** on an install where a one-app roll already left two workloads,
run `kubectl -n <namespace> delete <deployment|statefulset> wip-<app>` for the
kind the app no longer renders, or, with this deployer, `wip-deploy add-app
<app> --tag <tag> --name <install>`, which applies the app even when the tag is
unchanged.
