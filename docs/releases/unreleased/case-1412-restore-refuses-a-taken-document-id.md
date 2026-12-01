---
section: action-required
cases: [1412]
---

### A restore or merge that would put one `document_id` in two namespaces is refused

A `document_id` is unique install-wide — it is the document's Registry
`entry_id`, and the Registry's index on `entry_id` is global — so one id held by
two namespaces is corruption, not a second document. Every read and delete
resolves a document by its id alone: with the id held twice, whichever row
MongoDB returns answers, and a hard delete asks `deletion_mode` of that row's
namespace, which the caller never named. Nothing on the restore path said so. An
ID-preserving restore writes the archive's rows straight to MongoDB, documents
before the Registry entries whose global index does refuse, so an archive whose
ids this install already held landed its documents and failed afterwards, leaving
the collision behind.

Both ID-preserving modes now check before writing anything:

- **`POST /namespaces/{namespace}/restore`** (mode `restore`) refuses an archive
  carrying a `document_id` this install already holds in a namespace other than
  the one it writes, and one carrying the same `document_id` under two of its
  own namespaces. A dry run refuses exactly what the real run refuses.
- **The same route with mode `merge`** refuses the same, per namespace pair, and
  a merge into a namespace that already holds the ids is untouched: those are
  clashes, which `on_clash` decides.
- The document store now also indexes `(document_id, version)` unique
  install-wide (see the operational note), so a collision cannot arrive by any
  other write path either.

**Action:** a refused restore names the ids and where they already live. Either
run it as `mode='fresh'`, which re-mints every id and is what a copy beside the
original is for, or remove the namespace that still holds those ids first, then
run it again. Nothing is written by a refusal: no rows, no file bytes, no
reporting schema dropped.
