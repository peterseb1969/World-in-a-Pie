---
section: action-required
cases: [1635]
---

### Reporting: a reference field carries the id it resolved to

A reference field's reporting column holds the value as it was submitted: an
id, a synonym or an identity value such as `'Andorra'`. No column held the
document (or term, terminology or template) it resolved to, so a SQL join on a
reference had to match spellings, and found nothing when the spelling was not
the referent's id.

Each top-level reference field now also gets a `<field>_ref_id` column, the
canonical id the value resolved to, with a btree index. Join on it:
`doc_city.country_ref_id = doc_country.document_id`. Every document table also
gets a `references_json` column (JSONB, GIN-indexed) holding the document's
whole `references` array, so references inside an array or an object field,
which have no column of their own, reach SQL as well. A template field named
`references_json` is now written to `data_references_json`, as the other
system column names are.

A document whose template has a reference field of `reference_type: term`
never reached reporting: its row asked for a `<field>_term_id` column the table
does not have, and the insert failed. It lands now, with the term's id in
`<field>_ref_id`.

Existing tables gain both columns, and their indexes, on the next sync of the
template, and its views are rebuilt to show them. Rows already in a table keep
NULL in the new columns until they are rewritten: a later sync replaces a row
only on a higher revision.

**Action:** after upgrading reporting-sync, rebuild each namespace whose
templates have reference fields with a forced batch sync (this also brings in
the documents with term-typed references that never reached reporting):
`POST /api/reporting-sync/sync/batch?force=true&namespace=<ns>`. SQL that read a
reference field's column as an id should join on `<field>_ref_id` instead.
