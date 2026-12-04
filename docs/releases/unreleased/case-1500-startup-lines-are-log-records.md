---
section: operational
cases: [1500]
---

### The four services' startup and shutdown lines are log records, not prints

Registry, def-store, template-store and document-store wrote their startup
sequence with `print()`: 84 lines between them, from "Starting WIP Registry
Service..." through the health checks of their dependencies, the startup
backfills, and "MongoDB connection closed.". A print carries no time, logger name
or level, so those lines stood apart from the records around them, and a
"WARNING: …" line printed as plain text. They are now `logger.info` and
`logger.warning` records, at the level each line's text named.

**Action:** none. The lines read the same; they gain the time, logger name and
level every other line has.
