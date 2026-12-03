---
section: deployment
cases: [1528]
packages: [wip-deploy]
---

### `wip-deploy` help and the deploy guides state the current tag order and the console's grant

- `redeploy --help` said an app without a manifest pin renders at `--tag`. On
  `redeploy`, `--tag` moves no app: each app the new tag would move stays on
  the image it runs. The other verbs' `--tag` help is unchanged.
- The React Console examples in `install --help`, `add-app --help` and
  `wip-deploy examples` lacked the master-key grant, which the install
  requires for an app that declares `privileged_key`; they now pass
  `--privileged-app react-console` or `add-app --privileged`.
- The podman guide's "backend only" tip now drops `--privileged-app
  react-console` along with the app, and the dev guide says which key an app
  receives (its own, or the master key only with `--privileged-app`).
