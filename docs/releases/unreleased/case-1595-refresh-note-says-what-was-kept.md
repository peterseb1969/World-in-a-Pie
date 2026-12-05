---
section: fixes
cases: [1595]
---

### The refresh's closing note names what was kept in `.mcp.json`

`create-app-project.sh --refresh` rewrote `.mcp.json` whenever it could parse
it, keeping any servers or top-level keys the project added beyond `wip`. The
closing note said only that the file "has been regenerated", which read as
though the whole file was replaced. It now says the `wip` server was
regenerated and that any other servers or keys were kept.

**Action:** none. The file the engine writes is unchanged; only the note that
reports it.
