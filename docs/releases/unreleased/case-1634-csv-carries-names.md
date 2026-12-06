---
section: fixes
cases: [1634]
packages: [wip-client]
---

### A terminology CSV carries its terms' names

The CSV export of a terminology (`GET /api/def-store/import-export/export/{id}?format=csv`)
writes a `names` column. It holds each term's names as the JSON list a JSON
export carries under `names`, and is empty for a term without names. The CSV
import reads the column back, so a CSV round trip keeps every alias and
translation. Before, the column did not exist: a vocabulary moved by CSV lost
its names, and documents using them stopped validating.

- `column_mapping` can name another header onto `names`.
- A `names` or `metadata` cell that is not JSON refuses the import (400),
  naming the term, with nothing written. A `metadata` cell that was not JSON
  used to be dropped without a word.
- A CSV still carries no parent, deprecation reason, replacement or
  relations. The export and import descriptions, and the MCP
  `export_terminology` / `import_terminology` tools, say so. For a lossless
  move use JSON with `include_inactive=true`.

**Action:** a spreadsheet that reads a terminology CSV export by column
position sees a new `names` column after `status`. A CSV without the column
imports as before.
