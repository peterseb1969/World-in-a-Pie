<p align="center">
  <img src="../../images/WIP_logo_blue_small.png" alt="World In a Pie" width="160">
</p>

# WIP on Kubernetes (GHCR images, one deployer spec)

Deploy WIP to a Kubernetes cluster with `wip-deploy --target k8s` — the same spec layer as compose, rendered to k8s manifests and applied to the cluster your **current kubectl context** reaches at install time. The install records that cluster, and every later verb acts on it, whatever the shell then points at. Public GHCR images; no image builds.

> **Not deploying to a cluster?** Single host → **[podman quickstart](../podman/README.md)**. Hot-reload development → **[dev guide](../dev/README.md)**.

> **Status:** validated end-to-end on microk8s — a fresh install brought up all pods, the React Console + WIP-KB apps, an nginx ingress on the FQDN, and `/api/registry/health` answering through it. The upgrade/roll guidance (§7) comes from real cluster rolls done in this project.

---

## What you'll end up with

- WIP's services + infra as Deployments/StatefulSets in a namespace of your choice, images pulled from `ghcr.io/peterseb1969/*`
- An Ingress exposing WIP at your hostname over HTTPS (self-signed by default)
- Optional apps (React Console at `https://rc.<host>/`, WIP-KB at `https://kb.<host>/`, each on an origin of its own)
- A starter API key + Dex users, stored per the secrets backend

---

## Prerequisites

| Requirement | Notes |
|---|---|
| A **working cluster** + `kubectl` **context pointed at it** | `wip-deploy install` records the **active context** (with its kubeconfig and the cluster's identity): check `kubectl config current-context` before you install. Later verbs use the recorded cluster, not the active context. |
| A **StorageClass** (RWO PVCs) | For MongoDB / PostgreSQL / Garage / NATS. Get the name from `kubectl get storageclass`. |
| An **IngressClass** + a working ingress controller | ingress-nginx or Traefik (k3s's default). Get the class name from `kubectl get ingressclass`. See [the ingress controller](#the-ingress-controller) below. |
| An **FQDN that resolves to the ingress** | Point DNS at the ingress controller's external IP / load balancer (see the hostname note in step 5). |
| **git** + **Python 3.11+** | For the repo and the `wip-deploy` CLI. |

Images are **public** (no GHCR login). **On arm64 nodes (Raspberry Pi clusters) you must pin a multi-arch tag** — an amd64-only tag won't schedule.

<details>
<summary><b>Example: microk8s on arm64 Pis</b></summary>

```bash
# On the cluster: enable the pieces WIP needs
microk8s enable dns ingress hostpath-storage    # or a real storage addon (e.g. rook-ceph) for production

# Get a kubectl context on your workstation (or use `microk8s kubectl`)
microk8s config >> ~/.kube/config     # then `kubectl config use-context microk8s`

# Read the actual class names to pass to wip-deploy:
kubectl get storageclass        # e.g. microk8s-hostpath (or rook-ceph-block)
kubectl get ingressclass        # e.g. public / nginx
```
Namespaces must match `^[a-z][a-z0-9-]*$` — a name starting with a digit (e.g. `2606`) is rejected; use `wip-2606`.
</details>

---

## 1. Get the deployer CLI

```bash
git clone https://github.com/peterseb1969/World-in-a-Pie.git
cd World-in-a-Pie
git switch develop
python3 -m venv .venv && source .venv/bin/activate
pip install -e deployer
wip-deploy --help
```

## 2. Point kubectl at the target cluster

```bash
kubectl config current-context     # ← wip-deploy install applies HERE, and records it
kubectl get nodes                  # sanity: reachable, and note the node arch
```

## 3. Choose an image tag

Same rules as the [podman quickstart, step 2](../podman/README.md#2-choose-an-image-tag): immutable `YYYYMMDD<letter>` tags (each published multi-arch set is also `latest`, which an install without `--tag` pulls; pin a tag), and **multi-arch matters** — arm64 nodes need a tag built for `arm64`. Check on the [GitHub Packages page](https://github.com/peterseb1969?tab=packages). **Recommended multi-arch default: `20260628a`.**

## 4. Render and inspect first

k8s applies to a live cluster — look before you leap:

```bash
wip-deploy render --target k8s --namespace wip --hostname wip.example.internal \
  --registry ghcr.io/peterseb1969 --tag 20260628a --output-dir /tmp/wip-k8s
# review /tmp/wip-k8s: image tags, the Ingress host, storageClassName, the TLS Secret
```

## 5. Install

```bash
wip-deploy install \
  --target k8s \
  --namespace wip \
  --hostname wip.example.internal \
  --registry ghcr.io/peterseb1969 \
  --tag 20260628a \
  --storage-class <your-storageclass> \
  --ingress-class <your-ingressclass> \
  --ingress-controller nginx \
  --app react-console --image-tag react-console=20260629a --privileged-app react-console \
  --app wip-kb --image-tag wip-kb=20260629a
```

- **`--hostname` must be an FQDN that resolves to your ingress.** It's baked into the **Ingress host, the TLS cert SAN, and the Dex OIDC issuer** — all three must agree. A bare or non-resolving host produces the classic failure trio: `404`s, Dex redirecting to the wrong host, and cert-SAN mismatches. Point DNS at the ingress controller first. Each app is served at its own origin `<label>.<hostname>`, so every such name must resolve to the ingress too (a wildcard record `*.<hostname>` covers them).
- **`--namespace`** must match `^[a-z][a-z0-9-]*$` (no leading digit).
- **TLS** is self-signed by default (the deployer generates a cert + a `Secret` named `wip-tls`; override with `--tls-secret-name`, or `--tls external` to bring your own). Browsers/`curl` need `-k` or CA trust.
- **Apps** work exactly as in the [podman guide](../podman/README.md#installing-apps-react-console-wip-kb): `--app <name>` + `--image-tag <name>=<tag>` (key = the component or app name, the `--app` value, e.g. `wip-kb`; a key matching no enabled component or app is ignored, and install warns and lists the valid keys). An app runs at the tag its manifest pins, even when `--tag` is set, because apps are tagged in their own repos. Pass `--image-tag` to run another tag. An app whose manifest pins no tag renders at the platform tag, which its repo rarely publishes, so give such an app its `--image-tag`; without one the pod sits in `ImagePullBackOff`.
- It applies to the **active kubectl context** (re-confirm step 2) and records that cluster: the kubeconfig (`$KUBECONFIG`, else `~/.kube/config`), the context, and the cluster's identity (the UID of its `kube-system` namespace). Every later verb (`redeploy`, `add-app`, `app-deploy`, `user`, `stop`, `start`, `nuke`, `secrets pull`) runs kubectl with that kubeconfig and context, and first checks that the context still reaches the same cluster; if it reaches another one, the verb refuses before changing anything. `status` and `status --diff` check it too.
- **An install made before clusters were recorded** refuses every verb that changes the cluster until you pin it once: `wip-deploy redeploy --name wip --kube-context <context> [--kubeconfig <path>]`, naming the cluster it lives on. The same command re-pins after a kubeconfig moves or the cluster is rebuilt. `status` still reads, with a warning.

### The ingress controller

The install's front door is **`wip-caddy`**, the same public Caddy the podman/compose install runs. It holds every route, the auth gateway's `forward_auth`, the identity-header strip and the root redirect. The cluster's ingress controller only terminates TLS for `--hostname` and hands every request to `wip-caddy` through **one** Ingress (`wip-ingress`, path `/`). Inside the install, `wip-router` stays the internal API aggregator for apps, and `wip-app-edge` serves attached apps behind `wip-caddy`.

`--ingress-controller` (`nginx` or `traefik`, default `traefik`) picks the few annotations that one Ingress carries. `--ingress-namespace` names the namespace the controller's pods run in. The NetworkPolicy lets only those pods reach `wip-caddy`. The default is `ingress` for nginx (MicroK8s's addon) and `kube-system` for Traefik (k3s); a stock ingress-nginx install runs in `ingress-nginx`.

`--cluster-cidr pods=<CIDR>`, `services=<CIDR>`, `nodes=<CIDR>` (repeatable) give the cluster's own ranges. The app edge may not reach them through its "anywhere" egress rule, and the node ranges join the attach blocklist. Use the cluster's own node addresses, not a LAN it shares with other machines. `wip-deploy` warns about each kind left out. On an existing install, `wip-deploy redeploy --name <install> --cluster-cidr …` replaces the saved ranges. Where the API endpoint is not a node address (an HA control plane's virtual IP, a managed cluster's endpoint), give that address in `nodes=` too.

| | nginx | Traefik |
|---|---|---|
| Annotations on `wip-ingress` | unlimited body size, 1-hour read/send timeouts, no response buffering, HTTPS redirect | `router.entrypoints: websecure`, `router.tls: "true"` |
| Set on the controller yourself | nothing | see below |

Traefik's request read timeout and its header-alias handling are **entry-point settings of the controller**, not something an Ingress can set. On k3s, set them with a `HelmChartConfig` in `kube-system`:

```yaml
apiVersion: helm.cattle.io/v1
kind: HelmChartConfig
metadata:
  name: traefik
  namespace: kube-system
spec:
  valuesContent: |-
    ports:
      websecure:
        transport:
          respondingTimeouts:
            readTimeout: 3600s      # default 60s for the WHOLE request, body included: kills restores and large uploads
    additionalArguments:
      - "--entryPoints.websecure.http.aliasHeadersStrategy=delete"   # X_WIP_User spellings never pass as X-WIP-User
      - "--entryPoints.web.http.redirections.entryPoint.to=websecure" # HTTP -> HTTPS
```

Check the value keys against your Traefik chart's version before applying.

## 6. Verify

```bash
kubectl -n wip get pods                 # all Running / Ready
kubectl -n wip get ingress              # one Ingress, wip-ingress: host + address present
kubectl -n wip get deploy wip-caddy     # the front door is up
curl -k https://wip.example.internal/api/registry/health
# → {"status":"healthy","database":"connected","auth_enabled":true}
```

Then open **`https://rc.wip.example.internal/`** and **`https://kb.wip.example.internal/`**. (WIP-KB offers to bootstrap its namespace on first load — accept it.)

---

## Apps (React Console, WIP-KB) — optional

The step-5 command enables both UIs. They're **optional** — drop the `--app`/`--image-tag` lines for a headless API/MCP backend, or add just the one(s) you want:

| App | `--app` / `--image-tag` name | URL |
|---|---|---|
| React Console (admin UI) | `react-console` | `https://rc.<host>/` |
| WIP-KB (knowledge base) | `wip-kb` | `https://kb.<host>/` |

Each app is a separate image with its own tag, so pair every `--app <name>` with `--image-tag <name>=<tag>`. The key is the **component or app name**, the `--app` value (`wip-kb`, **not** `kb`; a key matching no enabled component or app is ignored, and install warns and lists the valid keys), and on arm64 nodes the app tag must be multi-arch too. Backend-only, then RC and KB added:

```bash
# headless (no UI):
wip-deploy install --target k8s --namespace wip --hostname wip.example.internal \
  --registry ghcr.io/peterseb1969 --tag 20260628a \
  --storage-class <sc> --ingress-class <ic>

# + React Console and WIP-KB (append to the same command):
  --app react-console --image-tag react-console=20260629a --privileged-app react-console \
  --app wip-kb        --image-tag wip-kb=20260629a
```

Same behaviour and caveats as the [podman guide's apps section](../podman/README.md#installing-apps-react-console-wip-kb).

---

## 7. Upgrading / rolling images

**Roll through `wip-deploy`, so the saved spec and the cluster agree.** Check that the new tag exists in GHCR **for your node arch** first:

```bash
# 1) confirm the tag exists (Packages page, or skopeo):
skopeo inspect docker://ghcr.io/peterseb1969/registry:<newtag> >/dev/null && echo OK

# 2) preview: which images move, which stay, and why (changes nothing)
wip-deploy images --name wip --tag <newtag>

# 3) roll: writes the tag into the saved spec, re-renders, applies
wip-deploy redeploy --name wip --tag <newtag>
```

Apps keep their own images. Any app the new tag alone would move is pinned to the tag it runs, and `redeploy` names it. To move an app, pass `--image-tag <app>=<tag>` in the same call, or run `wip-deploy app-deploy <app> --tag <tag> --name wip` on its own. `app-deploy` renders the whole spec but applies only that app, plus any service whose rendered definition changed. Background and the dev-target caveats: [the WIP guide, Upgrading to a new tag](../../wip-guide.md#upgrading-to-a-new-tag).

> ⚠️ **`kubectl set image` is an escape hatch, not the upgrade path.** It changes the cluster without changing the saved spec. The next `redeploy`, `app-deploy` or `install` renders from the saved spec, so it puts back the old tags, or tags that have since been deleted from GHCR. A rollout to an image that no longer exists stalls: RollingUpdate keeps the old pods, so there is no outage, but you have to `kubectl rollout undo`. If you did roll by hand (deployment `wip-<svc>`, container `<svc>`; apps `wip-<app>` / `<app>`), bring the saved spec back in line with `wip-deploy redeploy --name wip --tag <the tag now live>`.

**Roll back a bad roll:** `kubectl -n wip rollout undo deployment/wip-<svc>`.

---

## 8. Day-2 operations

```bash
wip-deploy status --name wip            # what's deployed
wip-deploy stop   --name wip            # scale workloads to 0 (keeps objects + data)
wip-deploy start  --name wip            # scale back up
wip-deploy nuke   --name wip            # remove WIP's workloads; keeps the namespace, PVCs + Secrets
wip-deploy nuke   --name wip --remove-data   # delete the namespace, its PVCs and their PVs (data gone)
kubectl -n wip rollout undo deployment/wip-<svc>   # revert a bad image roll
wip-deploy user add <username> --email <email> --group <group> --name wip   # another Dex login
```

Dex logins (`admin`, `editor`, `viewer` by default) and their passwords are covered in [the WIP guide, §4.7](../../wip-guide.md#47-local-users-dex-static-users). `user add` applies the shared ConfigMaps and Secrets plus Dex's own manifest, which rolls the Dex pod; no other workload is touched.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `404` / Dex redirects to the wrong host / cert-SAN mismatch | `--hostname` isn't the FQDN that resolves to the ingress. Reinstall with the correct FQDN — it drives ingress host **+** TLS SAN **+** Dex issuer. |
| `ImagePullBackOff` | The tag doesn't exist **for the node arch** (arm64 needs multi-arch). Check the [Packages page](https://github.com/peterseb1969?tab=packages); roll to a tag that exists. |
| Namespace rejected | Must match `^[a-z][a-z0-9-]*$` — no leading digit (`2606` → `wip-2606`). |
| Pods `Pending` on PVCs | Wrong/absent `--storage-class`. `kubectl get storageclass`; reinstall with a valid RWO class. |
| Applied to the wrong cluster | `wip-deploy install` records the active `kubectl` context, so check `kubectl config current-context` before installing. Later verbs refuse when the recorded context reaches another cluster. |
| "this install records no cluster" | The install predates the record. Pin it once: `wip-deploy redeploy --name <install> --kube-context <context> [--kubeconfig <path>]`. |
| "that context now reaches cluster …" | The recorded context points at another cluster: the kubeconfig was edited, or the cluster was rebuilt. If the install should live there, re-pin with `redeploy --kube-context`; otherwise fix the kubeconfig. |
| Health `200` with empty body | Unrouted path — use the exact `/api/registry/health`. |

---

## What this guide leaves out

- **Single host** (podman) → the [quickstart](../podman/README.md); **hot-reload dev** → the [dev guide](../dev/README.md).
- **Hardening** — Let's Encrypt / external TLS, per-service keys, secrets backends: `docs/wip-guide.md` §7.
</content>
