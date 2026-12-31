---
section: fixes
cases: [1688]
---

### Paging through document versions returns every row once

`GET /documents` and `POST /documents/query` with page numbers could repeat
some rows and leave others out when the result held several versions of one
document: they share `document_id` and `created_at`, which was all the order
looked at. The order now ends in `document_id`, then `version` with the newest
first. Cursor paging was not affected.

Document-store builds one new index at its first start and drops the one it
replaces, so listing one template's documents still reads a page from the index.
