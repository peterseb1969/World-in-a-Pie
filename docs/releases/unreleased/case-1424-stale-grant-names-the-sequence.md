---
section: fixes
cases: [1424]
packages: [wip-deploy]
---

### A stale master-key grant names the calls that drop it, and what they take with it

An app enabled with `--privileged` whose manifest does not declare `privileged_key` is refused at validation: it would be granted the install's master key without asking for it. The refusal said only "remove the grant", and there is no flag for that — `add-app --privileged` only ever grants, and re-running `add-app` without it is the no-op that leaves an existing grant in place. The refusal now spells out the sequence with this install named:

```bash
wip-deploy remove-app <app> --name <install>
wip-deploy add-app <app> --name <install>
```

Re-adding without `--privileged` leaves the app ungranted, which is the point. The removal is not inert, though: `remove-app` drops the whole app reference and `add-app` puts back a bare one, so what this install had put on that app goes with it and has to be named again:

- **The app's own key is replaced** — it leaves the key file, the Registry revokes the old value at its next import, and the re-add mints a new one.
- **`app-namespace` grants go** — namespaces reserved for the app on this install, and the read or write access given to it, live on the reference the removal drops (what the app's own manifest declares is unaffected). Re-apply each the way it was given: `wip-deploy app-namespace add <app> <namespace>` for a namespace reserved for the app, `wip-deploy app-namespace add <app> <namespace> --access read|write` for access to a namespace it does not own (without `--access` the app would become that namespace's owner, with admin on it).
- **A `--tag` override goes** — without naming it again the app comes back on the install's base tag.
- **On a `--target dev` install the source binding goes too** — name `--app-source <checkout>` or `--app-from-registry` on the re-add; an add that would leave a dev app nothing to build is refused with the options listed.

**Action:** after that sequence, re-apply the app's `app-namespace` grants, its `--tag` override and, on a dev install, its source binding; the app runs on its newly minted key. The flag itself is unchanged: it grants, and has no `--no-privileged`.
