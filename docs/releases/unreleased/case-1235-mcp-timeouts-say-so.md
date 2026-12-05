---
section: fixes
cases: [1235]
---

### MCP: a timed-out call says it may still be running; an import waits for its rows

A call that outlived the MCP client's 30 s timeout answered `Error: ` with
nothing after it, so an agent read a CSV import that went on to complete as a
failure and could import it again. Every tool now answers a timeout as
"timed out waiting for WIP (<type>)". A timeout whose effect is unknown says
the request may still be running and must be checked before it is retried;
two known answers are narrower: a connect or pool timeout means WIP was not
reached and nothing was sent (CASE-1372), and a read or write timeout in the
import's template lookup or file preview means no import was submitted, so
calling again is safe (CASE-1474). `import_documents_csv`,
`migrate_documents`, `delete_namespace` and `start_restore` say how to check
(for a restore whose archive upload timed out, before any job id came back,
through `list_backup_jobs`). An error with an empty message is named by its
type.

How `import_documents_csv` waits for a long import is described with the
import job (CASE-1326).
