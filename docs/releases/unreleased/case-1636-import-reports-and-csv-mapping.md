---
section: fixes
cases: [1636]
packages: [wip-client]
---

### Imports report what they did, and a terminology CSV takes a column mapping

- **Ontology import into an existing terminology** reports the terminology's
  stored label. It reported the file's title (or the requested
  `terminology_label`), which the import never stores on an existing
  terminology.
- **Document import job:** each row result carries `status`: `created`,
  `updated` (a new version, or an in-place write on a `versioned: false`
  template) or `unchanged` (nothing written). The report counts `created`,
  `updated` and `unchanged`, and the job message reads e.g. "Import complete:
  249 row(s): 0 created, 0 updated, 248 unchanged, 1 failed, 0 skipped". It
  said "248/249 row(s) written" for rows that changed nothing. `succeeded`
  stays the sum of the three.
- **Terminology import's `update_existing`** was described as "Update
  existing terms". Import is extend-only: like `skip_duplicates`, it reports
  an existing term as skipped and never changes it. The descriptions on the
  three import routes and the MCP `import_terminology` tool say so now.
- **Terminology CSV import** takes an optional `column_mapping`
  ({csv_column: term_field}, e.g. `{"Code": "value", "Name": "label"}`): in
  the JSON body of `POST /api/def-store/import-export/import?format=csv`, and
  as a JSON query parameter on `/import/url`. A column it does not name keeps
  its own name. A mapping to anything but value, label, description,
  sort_order, status, metadata or names, two columns for one field, or a
  column the CSV lacks is refused with 400 before anything is written.

`@wip/client`: `defStore.importTerminologyCsv()` (CSV import, with
`column_mapping`); `ImportDocumentResult.status` and the `created` /
`updated` / `unchanged` counts on `ImportJobResult` (optional, absent from an
older server).
