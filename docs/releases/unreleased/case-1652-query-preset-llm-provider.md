---
section: new
cases: [1652]
---

### The query preset's askBar can run on Anthropic or on any OpenAI-compatible model

An app created with `--preset query` gets an askBar whose model is chosen by
configuration. Two providers sit behind one interface (`server/lib/llm.ts`), and
the tool loop (`server/lib/agent-loop.ts`) is the same for both:

- `anthropic`, the default, behaves as before. `ANTHROPIC_API_KEY`,
  `ANTHROPIC_API_KEY_FILE` and `CLAUDE_MODEL` keep working.
- `openai-compatible` covers oMLX, Ollama, vLLM, LM Studio and hosted
  OpenAI-compatible services. It is set with `LLM_PROVIDER`, `LLM_BASE_URL`
  and `LLM_MODEL`, plus `LLM_API_KEY` or `LLM_API_KEY_FILE` when the endpoint
  needs a key.

The `/settings` page shows the provider, endpoint, model, where each comes from,
and the key (masked). An admin can change any of them at runtime: the change is
tested with one completion carrying one tool before it is applied, and persisted
to `LLM_SETTINGS_FILE` (never holding a key) and the provider's key file when
those are set. An endpoint that refuses tool calls is reported as such.

The admin endpoint is now `/api/config/llm`. It replaces
`/api/config/anthropic-key`, and the generated settings page uses it.

**Action:** none for existing apps. The preset's files are copied when an app
is created, so an app made before this keeps its Anthropic-only agent until its
owner copies the new files over. An app that runs a local model from a
container sets `LLM_BASE_URL` to `host.containers.internal` (podman) or
`host.docker.internal` (docker), not `localhost`.
