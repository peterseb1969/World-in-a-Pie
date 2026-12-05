---
section: action-required
cases: [1617]
packages: [wip-client, wip-toolkit]
---

### A system archive must carry its salt, and a key grant is restored as it is spelled

- **`source.salt` is required.** A Registry system archive without the
  runtime-key salt (one made before archives carried it, with only
  `source.salt_fingerprint`) is refused with 422, on any restore, including
  onto a stack with the same salt. An archive whose salt is empty is still
  refused with 409 `salt_mismatch` when it would have to be adopted.
  `@wip/client` types `ArchiveSource.salt` as a required string.
- **A key grant's subject is restored as the archive spells it.** An
  `api_key` grant archived as `apikey:<name>` is no longer rewritten to the
  bare key name, and two grants of one key under the two spellings are no
  longer merged into one. Today's backups write the bare name, as the grant
  API stores it.

**Action:** take a fresh system backup (`POST /api/registry/system-backup`)
after upgrading; an archive taken by an earlier release may not restore.
