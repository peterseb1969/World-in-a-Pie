---
section: fixes
cases: [1537]
---

### A deeply nested `column_mapping` or `namespace_map` is refused, not a 500

A CSV/XLSX import whose `column_mapping` form field is nested deeper than the
JSON decoder can follow is refused with `422` ("column_mapping is nested too
deeply"). A restore whose `namespace_map` is nested that deep is refused with
`400` ("namespace_map is nested too deeply"). Both failed with `500` before.
Nothing is written in either case: the import parses the field before it
creates any job, and the restore parses it before it creates a backup job.
