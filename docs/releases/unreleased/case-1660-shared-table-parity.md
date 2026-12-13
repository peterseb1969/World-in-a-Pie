---
section: fixes
cases: [1660]
packages: [wip-client]
---

### Parity reads a reporting table two templates share correctly, and names rows no template counts

Two templates of one namespace can write to one reporting table (the same
`reporting.table_name`). With both syncing, the parity check reported two
false findings:

- **A count mismatch on each template.** Each template's row counted every row in the table against its own documents. Each now counts only the rows carrying its `template_id`, together with any shared template parity counts with it.
- **`bookkeeping_row_missing` on the second template.** When the second template's version needed no column the table lacked, reporting-sync recorded no migration row for it. It now records one, with no SQL. An existing install gets the row the first time the new reporting-sync ensures that template's table: at the template's next document or template event, or at a batch sync.

Rows that no syncing template counts are reported in a new field,
`unclaimed_rows` (`{table, rows, error}` per table, with `include_counts`).
These are usually rows of a template whose sync was turned off, or that no
longer exists. An entry with rows fails the verdict (reason `unclaimed_rows`
on the table). A table the check could not read has `error` set instead, and
leaves the verdict unverified (`check_failed`). The self-heal monitor leaves
both to an operator, since no sync removes such rows. `@wip/client` carries
the field (`UnclaimedRows`).

**Action:** none. A namespace that newly shows `unclaimed_rows` holds rows
that belong to no template still syncing into the table: delete them by their
`template_id`.
