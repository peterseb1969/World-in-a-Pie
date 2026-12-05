---
section: fixes
cases: [1592]
packages: [wip-deploy]
---

### The `--image-tag` drop is warned, not silent — and the deploy guides match the code

An `--image-tag` override that names no enabled component or app is never
consulted — the install and `redeploy` paths print a `--image-tag` warning
for it, so the drop is not silent. The `redeploy` help no longer claims a
silent drop at the base tag, and the warning now splits by branch: a key
that is declared but not enabled names the app or component that is not
deployed in this install; an unknown key says the service it was meant for
renders at the tag it would have without one (its manifest pin, else the
base tag), not the base tag the old wording named.

The podman quickstart no longer calls a mismatched or un-`--app`-ed
`--image-tag` "silently ignored"; it says the override is ignored and the
install prints a `--image-tag` warning. The dev guide qualifies its
hot-reload claim — an app with a `Dockerfile.dev` runs a dev server that
reloads, and one without it is built from its production Dockerfile — and
gives the source-built tag as `<name>:dev-<install>`, the tag the dev target
builds.

**Action:** none. No tag, image or deployment changes; only the help, the
warning and the guides an operator reads.