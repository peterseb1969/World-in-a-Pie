---
section: fixes
cases: [1551]
---

### Reporting: a template's references include its array fields

The entity-references view of a template (`GET /entity/template/{id}/references`)
listed a field's `terminology_ref` and `template_ref` but not an array field's
`array_terminology_ref` and `array_template_ref`. It now lists all four, with
`field_path` naming the slot (`fields.<name>.array_terminology_ref`), as the
referenced-by view already did.

**Action:** none.

### Reporting: a long table gets every index

Reporting named a table's indexes `<table>_<suffix>`. PostgreSQL cuts a name at
63 bytes, so on a version table of 59 bytes or more (a template value of 51
bytes or more at version 1) several index names were cut to the same name and
only the first was created: the status, identity-hash, created-at and partial
unique identity indexes were missing, from 61 bytes the template-id index,
from 62 the term-references index, and on a 63-byte table every index. A name that
does not fit now ends in a short hash of the full name, so each index is
created. The catch-up of the term-references and full-text indexes now looks
for an index on the column, whatever it is called, so it neither re-creates an
index that exists under an older name nor, on a 63-byte table, re-runs on every
start.

Tables created before this change keep their indexes as they are; an index
that was skipped is created only for the term-references and full-text columns.

**Action:** for a template with a version table of 59 bytes or more (a value
of 51 bytes or more without a `reporting.table_name`), the other skipped
indexes come back with a force rebuild of its reporting tables:
`POST /api/reporting-sync/sync/batch/{template_value}?force=true&namespace=<ns>`,
once per namespace that holds its documents. Readers see the template's tables
missing until the rebuild completes.
