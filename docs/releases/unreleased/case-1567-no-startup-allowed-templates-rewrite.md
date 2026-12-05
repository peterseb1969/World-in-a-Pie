---
section: operational
cases: [1567]
---

### Document-store no longer rewrites a file's stored `allowed_templates` at startup

The startup background task that converted every file row's
`allowed_templates` from template values to canonical template ids is gone,
with the module behind it
(`components/document-store/src/document_store/services/allowed_templates_ids.py`)
and the summary line it logged. Nothing in the platform converts a stored row
any more.

Enforcement did not depend on that rewrite. Reading a file's restriction
resolves what the row holds through the Registry, in the file's namespace, on
every use (`file_service.stored_allowed_templates`), and both comparisons go
through it: the re-upload of identical bytes whose requested restriction the
stored file does not carry, and the document validation that refuses a file
whose list does not name the document's template. So a row that still holds
values — stored before writes resolved ids, or restored from an older
archive — restricts exactly the templates its values name.

The resolve also follows a Registry merge of two templates: an entry whose
template was merged into another restricts the template that now holds it.

**Who notices:** an install carrying such rows keeps them as they are. File
responses echo the stored list, so `GET /files` and `GET /files/{file_id}`
report values for those rows where the startup task used to report ids after
the next start. A row stored with an empty list likewise keeps it and is
reported as `[]` rather than `null`; it restricts nothing, as before. An entry
that names no template is no longer announced once at
startup: it shows where it bites, in the refusal that names the file and its
list.

**Action:** none.
