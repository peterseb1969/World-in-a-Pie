---
section: action-required
cases: [1619]
packages: [wip-deploy]
---

### The pre-rename `deployment.json` is no longer read, migrated or removed by the deployer

**wip-deploy.** Install state was persisted as `deployment.json` until
2026-05-06, when the deployer moved it to `deployment.deployer-state` so
`kubectl apply -R -f <install_dir>` would not read it as a manifest. Every
file written under the old name carries state format 1; the deployer reads
only format 6 and refuses the rest, so its loaders refuse that file. What still
read the old name were the paths that check no format: `install` migrated
or parked the file ahead of the apply, and `render`'s live-install guard,
`nuke --purge-all`'s k8s detection, `nuke --remove-data` and the saved
target/runtime reads all counted it. All of that is gone. An install
directory that still holds `deployment.json` now reads as one that holds no
state at all: `install` takes it for a first install with no previous spec
to guard, `render` will overwrite the directory, `nuke --purge-all` no
longer counts it as a k8s install, and nothing removes the file — where on
k8s `kubectl apply -R -f <install_dir>` reads it as a manifest and fails.

**Action:** before upgrading, delete or rename any
`~/.wip-deploy/<name>/deployment.json`. Its format-1 state has been
unusable by the deployer for a long time; the file records nothing the
current deployer can act on.