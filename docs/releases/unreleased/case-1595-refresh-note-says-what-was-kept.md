---
section: fixes
cases: [1595]
---

### The refresh's closing note names what was kept in `.mcp.json`

A refresh (`create-app-project.sh` run on an app folder that is not empty) kept
any servers or top-level keys the project added to `.mcp.json` beyond `wip`. The
closing note said only that the file "has been regenerated", which read as
though the whole file was replaced. It now says the `wip` server was
regenerated and that any other servers or keys were kept.

**Action:** none. The file the engine writes is unchanged; only the note that
reports it.
