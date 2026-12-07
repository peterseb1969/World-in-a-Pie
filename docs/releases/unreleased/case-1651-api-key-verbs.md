---
section: new
cases: [1651]
packages: [wip-deploy]
---

### `wip-deploy api-key` declares, changes and removes API keys on an existing install

Before this change, only `install` could declare an API key in the spec
(`--api-key` / `--api-keys-file`). `wip-deploy api-key add|update|remove|list
--name <install>` now edits the saved spec's `auth.api_keys` and applies it.
A key restarts no service; the Registry re-imports the key file.

- `add` takes the key as JSON, validates it as `install --api-key` does, and
  generates `secrets/<key>-api-key`. If that file already exists, `add` keeps
  its plaintext.
- `update` replaces the declaration and keeps the key.
- `remove` revokes the key with its grants and deletes its secret.
- `list` shows each key's name, namespaces and grants, never the plaintext.

Keys that wip-deploy derives itself (apps', the canary, the app edge's) are
refused.

**Action:** none. To turn a runtime key into a declared one, write its
plaintext to `secrets/<key>-api-key` and run `api-key add` under the same
name.
