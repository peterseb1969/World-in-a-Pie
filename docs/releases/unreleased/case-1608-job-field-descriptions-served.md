---
section: fixes
cases: [1608]
---

### The served job model describes its own fields

Every document-store endpoint that hands back a job serves `BackupJobSnapshot`,
and its field descriptions lived on the stored `BackupJob` model, which the
OpenAPI document never carries. Nineteen of the snapshot's twenty fields were
served bare, so Swagger said nothing about them and the surfaces built around
the job — the MCP tools, the TypeScript client, the design docs — each
described them in their own words and drifted.

The snapshot now takes each field's description from the stored model, so the
spec and Swagger describe a job the way the record does, and a field added to
the snapshot without one fails the model's tests. `archive_size` says when it
is set: a backup records it once its archive is on disk or in the bucket, a
restore when the job is created from the archive it writes from. The MCP
`get_backup_job` description no longer restates the fields, and no longer says
`archive_size` arrives with a completed backup — a restore sets it at creation.

**Action:** none — the response shape is unchanged; only descriptions were
added to the served spec. An app that read the job's fields off the MCP tool
text can read them off the spec instead.