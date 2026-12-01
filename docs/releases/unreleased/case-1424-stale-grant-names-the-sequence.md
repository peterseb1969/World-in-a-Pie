---
section: fixes
cases: [1424]
packages: [wip-deploy]
---

### A stale master-key grant names the calls that drop it

An app enabled with `--privileged` whose manifest does not declare `privileged_key` is refused at validation: it would be granted the install's master key without asking for it. The refusal said only "remove the grant", and there is no flag for that — `add-app --privileged` only ever grants, and re-running `add-app` without it is the no-op that leaves an existing grant in place. The refusal now spells out the sequence with this install named:

```bash
wip-deploy remove-app <app> --name <install>
wip-deploy add-app <app> --name <install>
```

Re-adding without `--privileged` leaves the app ungranted, on the key of its own it was already running with. The flag itself is unchanged: it grants, and has no `--no-privileged`.

On a `--target dev` install the app's source binding leaves with the removal, so name it again on the re-add (`--app-source <checkout>` or `--app-from-registry`); an add that would leave a dev app nothing to build is refused with the options listed.
