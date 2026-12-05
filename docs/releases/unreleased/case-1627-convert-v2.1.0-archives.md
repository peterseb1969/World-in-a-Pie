---
section: action-required
cases: [1627]
packages: [wip-toolkit]
---

### Data from v2.1.0 comes forward through a converted backup

A v2.1.0 install does not upgrade in place. Its data comes forward as
namespace backups: install this release fresh, convert each archive the
v2.1.0 install wrote, and restore it.

```bash
python -m wip_toolkit.convert_archive OLD.zip NEW.zip
```

The converter reads an archive written by v2.1.0 (format 3.0) or a flat
v2.0 one, and writes one this release's restore accepts:

- each namespace config gets a new `namespace_id`;
- each term's `aliases` and `translations` become `names`, so they resolve
  again;
- each non-draft template version gets `referent_identity_paths`, worked out
  from the templates in the archive;
- each document's bare identity synonym is qualified by its template
  (`{"@template": …}`).

It works offline and keeps format 3.0. It refuses an archive that already
carries namespace ids or states format 3.1 or later. It also refuses, naming
what it found:

- an archive with a template version whose identity path ends at a term or
  reference field inside a nested template (`address.country`). v2.1.0
  resolved neither inside a nested template, so those documents' identity
  cannot be brought to this release's rule. That data does not come forward;
- an archive with a document whose identity fields come from a template the
  archive does not carry, whether its own or an ancestor's. Whether its
  identity synonym needs the qualifier cannot be told. Back up the
  namespaces involved together, in one archive.

A template version whose identity path runs into a parent or nested template
the archive does not carry is left without `referent_identity_paths`, and the
converter lists it. Documents of that version can be read but not written
until a new version is saved and they are migrated to it. Backing up every
namespace those templates come from in one archive avoids it.

v2.1.0 hashed a term or reference identity field from its spelling, while
this release hashes the referent it resolves to. The restore's validation
reports the difference as `identity_hash_mismatch`.

v2.1.0 has no system backup, so keys, grants and reservations are not in
any archive.

**Action:** to carry a v2.1.0 install's data forward:

1. Back up each namespace on v2.1.0.
2. Install this release fresh.
3. Convert each archive.
4. Restore each archive with `mode=restore`. Do this before creating the
   API keys that reserve those names.
5. Run `POST /api/document-store/maintenance/rehash-identities` for each
   namespace, with `dry_run: true` first. Two documents that v2.1.0 kept
   apart under two spellings of one term are reported as a collision and
   left for vocabulary curation.
6. Re-create the keys, grants and reservations by hand.
