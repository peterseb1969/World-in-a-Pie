---
section: fixes
cases: [1498]
---

### The mandatory-fields check runs on a document's head row

`POST /backup/namespaces/{namespace}/validate` — and the validation every
restore starts — looked for mandatory fields with no value on **every active row**
of a document. For the usual document, whose superseded rows are inactive, that
is one row. A merge restore with `older_versions: keep` leaves several active
rows for one document on purpose, and each of them then raised its own findings,
including for a field a later PATCH has since filled in. `GET /health/integrity`
counted them all in `summary.mandatory_fields_missing`.

It now checks the document's head row only: the highest version stored for that
`(namespace, document_id)`, read from the collection rather than from the rows
the scan's `status`, `template_id` or `limit` filters happened to reach. A head
row that is inactive is a deleted document, which has no next write to fail, so
none of its rows is checked. A document whose rows have the shape a write
leaves — one active row over its superseded ones — is reported exactly as
before.

**Action:** none. Findings naming a `mandatory_field_missing` on a superseded
or deleted document stop appearing; those on a live document's head row are
unchanged.
