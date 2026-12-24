---
section: deployment
cases: [1674]
---

### AuthorAssist keeps its AI settings and typed provider keys across restarts

AuthorAssist's image `20261222a` keeps Settings → AI models (the providers and
the model per use) in a JSON file instead of a WIP namespace. The manifest now
sets `AI_SETTINGS_FILE=/data/ai-settings.json` and `AI_KEYS_DIR=/data/ai-keys`,
both on AA's existing `settings` volume, so the settings and a key typed for a
provider other than Anthropic survive a restart.

The manifest no longer reserves the namespace `aa-settings`, and AA's key loses
its access to it. Settings an older image stored there are not carried over:
enter them again in Settings → AI models. An `aa-settings` namespace that exists
stays until an operator deletes it.

**Action:** move AA to `20261222a` in the same apply that picks up this
manifest; images up to `20261206a` still keep their AI settings in
`aa-settings`. An install whose saved spec pins AA's tag (`tag_overrides`) keeps
the old image on a plain `redeploy`, so name the tag:
`wip-deploy add-app wip-aa --tag 20261222a --name <install>`.
