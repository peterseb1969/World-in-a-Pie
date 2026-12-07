---
section: deployment
---

### React Console keeps its NL Query model across restarts

`apps/react-console/wip-app.yaml` gives React Console a 16Mi `settings` volume
at `/data`, with `LLM_SETTINGS_FILE`, `ANTHROPIC_API_KEY_FILE` and
`LLM_API_KEY_FILE` pointing into it, and pins image `20261207a`. The model an
admin chooses for NL Query on the API Keys page (Anthropic or an
OpenAI-compatible endpoint) and its key are written there and read back at
start.

On k8s the volume makes React Console a StatefulSet instead of a Deployment.
Either a full `wip-deploy redeploy --name <install>` or a one-app roll
(`app-deploy react-console --tag <new tag>`, or `add-app react-console --tag
<tag>`) removes the old Deployment.

React Console also takes the operator's `secrets/extra-ca` as
`NODE_EXTRA_CA_CERTS`, like wip-kb, so its NL Query can reach an internal
endpoint with a private certificate. Without the secret nothing changes.
