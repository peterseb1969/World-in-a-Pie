---
section: action-required
cases: [1244, 1059]
---

### Apps-only installs are retired: `--apps-only`, `--remote-wip` and `import-bundle` are gone

An apps-only install ran an app's containers with no WIP backend of its own, against a remote WIP. Its apps had no login in front of them and ran on the install's `api-key` instead of a key of their own. In a non-privileged-only apps-only install, the render also died with a traceback after writing the secret store.

An app that runs away from its WIP is now **attached** to it instead: the app runs with its own deployment and its own Console key, and the WIP's platform admin records it (`POST /api/registry/attachments`, with the app-edge module on). The WIP then serves it at `https://<name>.<hostname>/`, behind the auth gateway.

Removed:

- `install`/`validate`/`show-spec`/`render --apps-only` and `--remote-wip`
- the `import-bundle` verb
- the external-CA mount into app containers
- the spec fields `modules.suppress_core`, `network.remote_wip_url` and `network.external_ca_mount`
- the activation predicate `requires_core`

**Action:**

- **An apps-only install** no longer loads: its saved state is from an older deployer, which this one does not read (see the CASE-1566 note). `nuke` removes it without the saved spec: run `wip-deploy nuke --name <install> --remove-data --remove-secrets`, with `--secrets-location` if its secret store is not the default for its name, and attach its apps to the WIP they used. Without `--remove-secrets` the store keeps the remote WIP's `api-key` the bundle brought, and a later install into the same store would take it as its own master key.
- **An apps-only app the WIP's router cannot reach** (on a laptop behind NAT, say) cannot be attached. Run it self-hosted: pointed at the WIP's public URL, with a Console key of its own (wip-guide §4.3). It has no gateway login and no origin under the hostname (wip-guide §6.5).
- **An install that runs its own WIP but was given `--remote-wip`** (its apps pointed at another WIP): its backend and data are untouched. Re-install it with the same flags minus `--remote-wip` (`--reconcile`), so its apps use its own WIP, or attach them to the other one.
