---
section: fixes
cases: [1681]
packages: [wip-deploy]
---

### A one-app compose or dev roll runs only that app's post-install hooks

On compose and dev, a scoped apply (`add-app` on an enabled app, `app-deploy`,
`redeploy <svc>…`) brought up and waited for the named services only, then ran
every active component's post-install hooks and Garage provisioning. A roll
of one app could fail on an unrelated container that was unhealthy or
restarting, and every roll re-ran hooks that had no reason to run. The scoped
apply now runs only the named services' hooks, and Garage provisioning only
when `garage` is among them, as the k8s path already did. With `--no-wait`,
only the named services' hooks are listed as skipped. A full apply is
unchanged.
