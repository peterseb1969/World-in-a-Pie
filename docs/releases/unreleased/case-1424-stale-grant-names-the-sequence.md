---
section: fixes
cases: [1424]
packages: [wip-deploy]
---

### A stale master-key grant names the calls that drop it, and what they take with it

An app enabled with `--privileged` whose manifest does not declare `privileged_key` is refused at validation: it would be granted the install's master key without asking for it. The refusal said only "remove the grant", and there is no flag for that — `add-app --privileged` only ever grants, and re-running `add-app` without it is the no-op that leaves an existing grant in place. The refusal now spells out the sequence, and captures what the removal takes with it before anything is removed:

```bash
wip-deploy app-namespace list <app> --name <install>   # what its key reaches, and where each grant came from
wip-deploy remove-app <app> --name <install>
wip-deploy add-app <app> --name <install>
```

Re-adding without `--privileged` leaves the app ungranted, which is the point. The removal is not inert, though: `remove-app` drops the whole app reference and `add-app` puts back a bare one, so what this install had put on that app goes with it and has to be named again. The refusal does that naming for this install: the re-add it prints already carries the app's `--tag` override and, on a dev install, its source binding, and it prints one `app-namespace add` call per namespace the install had given the app:

- **The app's own key is replaced** — it leaves the key file, the Registry revokes the old value at its next import, and the re-add mints a new one.
- **`app-namespace` grants go** — namespaces reserved for the app on this install, and the read or write access given to it, live on the reference the removal drops (what the app's own manifest declares is unaffected). `add-app` takes no namespace option, and `app-namespace add` refuses an app the install does not run, so each grant is re-applied *after* the re-add rather than as a flag on it: `wip-deploy app-namespace add <app> <namespace> --name <install>` for a namespace reserved for the app, `wip-deploy app-namespace add <app> <namespace> --access read|write --name <install>` for access to a namespace it does not own (without `--access` the app would become that namespace's owner, with admin on it). The `--description` and `--setting` values an owned namespace was reserved with are not in `app-namespace list` output; read them off the install's saved spec.
- **A `--tag` override goes** — without naming it again the app comes back on the tag it renders at with no override: its own manifest's `image.tag`, if it declares one, and otherwise the install's base tag.
- **On a `--target dev` install the source binding goes too** — name `--app-source <checkout>` or `--app-from-registry` on the re-add; an add that would leave a dev app nothing to build is refused with the options listed.

**Action:** before the sequence, write down what the app has on this install — `wip-deploy app-namespace list <app> --name <install>` for the namespaces, plus the app's `--tag` override and, on a dev install, its source binding; the refusal lists all of these once it fires, since it runs before the removal. After the sequence, re-apply the `app-namespace` grants with `app-namespace add`, and name the tag or source binding on the re-add; the app runs on its newly minted key. An install that lives outside `~/.wip-deploy/<name>/` gets one more line on the failure, telling the operator to pass `--install-dir <dir>` where the commands above say `--name <install>`. The flag itself is unchanged: it grants, and has no `--no-privileged`.
