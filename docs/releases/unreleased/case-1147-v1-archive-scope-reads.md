---
section: action-required
cases: [1147]
packages: [wip-client]
---

### System backups are version 2

A runtime key's `namespaces` list stopped giving read on its own (it is a
scope; read comes from a grant). Keys that existed then were given the read
grants they relied on, once, at the Registry's start.

System backups now write `version: 2`: every read a key has is a grant in the
archive. A `version: 1` archive is refused (see the CASE-1618 note).

**Action:** a Registry from before this release refuses a version 2 archive;
restore it on a Registry at least this new.
