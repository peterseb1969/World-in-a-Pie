---
section: action-required
cases: [1618]
packages: [wip-client]
---

### A version 1 system archive is refused

A Registry system restore of a `version: 1` archive is refused with 422. It
no longer writes read grants for a key's `namespaces` list. The report's
`scope_read_grants` field and the skip reasons `scope_namespace_absent` and
`scope_key_not_restored` are gone, and `@wip/client`'s `SystemArchive.version`
is `2`. Version 1 archives come only from develop builds: no release wrote one.
Earlier notes in this release that say the archive "stays version 1" describe
the format before backups moved to version 2.

**Action:** restore a version 1 archive on the build that made it, and take a
new system backup there, before upgrading.
