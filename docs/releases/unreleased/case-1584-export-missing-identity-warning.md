---
section: fixes
cases: [1584]
packages: [wip-toolkit]
---

### The export's missing-identity warning names the refusal, not only the partial restore

`wip-toolkit export` warns when the Registry returned no identity row for an
entity it archived. The warning said the archive "restores without these rows,
so they will not resolve by their canonical ids or synonyms". That holds while
the archive keeps identity rows for the namespace. When a namespace's rows are
all missing the archive carries entities and no identity row for that
namespace, and a restore refuses it instead of restoring without them, unless
run with `--allow-missing-identity` (mode restore only) — the namespace it
would restore has entities but nothing that resolves by id. The warning now
names both outcomes.
