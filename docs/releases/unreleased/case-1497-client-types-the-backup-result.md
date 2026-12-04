---
section: fixes
cases: [1497]
packages: [wip-client]
---

### `@wip/client` types the result a completed backup job records

A completed backup job records `result.mode: "backup"`,
`result.template_versions_left_out` in total and, for each namespace that left
any out, `result.namespaces[<ns>].template_versions_left_out`.
`BackupJobSnapshot.result` named a type for a restore's result
(`RestoreJobResult`) and an import's (`ImportJobResult`), and is typed as the
validation's `NamespaceIntegrityResult`; a backup's own result had nothing to be
read as. It has `BackupJobResult` now. The MCP `get_backup_job` description
spells out the backup's keys, where it named only the validation's findings and
the import's row report.

**Action:** none — the wire format is unchanged. An app that reads the omission
count off a backup job can drop its cast to a free-form object.
