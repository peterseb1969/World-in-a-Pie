---
section: fixes
cases: [1446]
packages: [wip-deploy]
---

### The stale-grant advice names commands that run as printed

CASE-1424's refusal told the operator to name an app's `app-namespace` grants
"again on the re-add", but `add-app` takes no namespace option, and
`app-namespace add` refuses an app the install does not run: the grants go back
*after* the re-add, each by its own call. The advice also spelled the re-add
bare, which a dev install refuses for want of a source. The refusal now fills
itself in from this install's spec — the re-add it prints carries the app's
`--tag` override and, on a dev target, its `--app-source <checkout>` or
`--app-from-registry`, and one
`wip-deploy app-namespace add <app> <namespace> --name <install>` line per
namespace the install had given the app (with `--access read|write` where the
app had access rather than ownership, and a pointer to the saved spec for an
owned namespace's `--description`/`--setting` values).

Two statements around it were wrong. The release note lacked the step that has
to come before the removal — `wip-deploy app-namespace list <app>
--name <install>`, to record what the app holds while the reference is still
there — and its `app-namespace add` lines named no install. And "without
naming it again the app comes back on the install's base tag" held only for
apps without a tag of their own: an app that pins `image.tag` in its manifest
renders at that pin, above the base tag, so an override-less re-add returns it
there.

A validation failure now also says when the install it is about lives somewhere
other than `~/.wip-deploy/<name>/`: where its advice says `--name <install>`,
pass `--install-dir <dir>` instead.

**Action:** none. Nothing is granted, revoked or refused that was not before;
only the commands an operator is told to type, and the prose around them.
