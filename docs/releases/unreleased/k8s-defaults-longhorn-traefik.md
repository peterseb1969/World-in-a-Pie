---
section: action-required
packages: [wip-deploy]
---

### A new k8s install defaults to Longhorn and Traefik

`install`, `render`, `validate` and `show-spec` with `--target k8s` now default
to `--storage-class longhorn`, `--ingress-class traefik` and
`--ingress-controller traefik`. They defaulted to `rook-ceph-block` and `nginx`.

**Action:** on a cluster with another storage class or with ingress-nginx, pass
all three flags to `install`. An existing install keeps the values in its saved
spec, and one saved before `--ingress-controller` existed still reads as nginx.

`scripts/redeploy-kb.sh` uses the kubectl context `k3s` unless `KUBE_CONTEXT`
names another.
