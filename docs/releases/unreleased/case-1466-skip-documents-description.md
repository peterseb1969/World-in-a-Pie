---
section: fixes
cases: [1466]
---

### `skip_documents` on a backup says what else it leaves out

`POST /api/document-store/backup/namespaces/{ns}/backup` described
`skip_documents` as "Skip the documents phase entirely". The flag has done more
than that: the archive also carries none of the documents' Registry entries, so
a restore does not receive entries claiming identity keys for documents that are
not there, and the manifest records `include_all_versions: false`. The field
description now says both, in the words the restore-side field already used, and
the MCP `start_backup` tool text with it.

**Action:** none. Nothing changed in what the flag does.
