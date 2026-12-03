---
section: operational
cases: [1412]
---

- **`document_id` is now indexed unique install-wide.** Document-Store builds
  `document_id_version_unique_idx` — `(document_id, version)`, unique, with no
  namespace in the key — at startup, outside Beanie, and retires
  `ns_document_id_version_unique_idx`, the namespace-scoped unique index it
  replaces. An install that already holds one id at one version in two
  namespaces cannot build it: startup then logs the colliding ids at CRITICAL and
  carries on, keeping the namespace-scoped index as the weaker backstop until the
  ids are resolved. **Action:** where that line appears, decide which namespace
  should hold each id and delete the other namespace, then restart the service so
  the index gets built. Do not repair this with a hard document delete: it
  resolves by id alone and removes the id's rows from both namespaces, including
  the copy you meant to keep.
- **`POST /namespaces/{namespace}/validate` reports `duplicate_document_id`.** A
  new integrity finding: one `document_id` whose rows live in more than one
  namespace — the duplicate at *different* versions, which no index can express
  and an interrupted restore leaves. It counts once per id and makes the job's
  `result.status` `error`. **Action:** delete the namespace that should not hold
  it — not a hard document delete, which resolves by id alone and would remove the
  copy you keep. The rows cannot be re-pointed, since one id names one document
  install-wide.
