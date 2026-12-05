---
section: action-required
cases: [1615]
packages: [wip-auth, wip-archive]
---

### Template-store no longer fills in `referent_identity_paths` at startup

Template-store used to derive `referent_identity_paths` at every start: for template versions stored without it, and again for every version with an identity path into a nested template. That pass is gone. Every non-draft version template-store writes today carries the field, so nothing current depended on it.

The field is new in this release, so an install upgrading from 2.1.0 holds versions without it:

- **A version whose identity fields have no dot** is unaffected: each path is classified from its top-level field.
- **A version with an identity path into a nested template** (`address.country`) and no `referent_identity_paths` now refuses every create or update of its documents with `identity_resolution_failed`. The startup pass used to stamp it first.
- **A version stamped by a development build from before nested templates had to be pinned** (2026-11-07 to 2026-11-15) is no longer derived again, so a stamp that left a path into an unpinned nested template out stays as it is.

**Action:** an archive converted with `python -m wip_toolkit.convert_archive` carries the field on every version the converter could work out, and the converter lists the versions it could not. For each listed version, save a new version of its template with every nested template pinned (`template_ref_version`): the new version is stamped when it is written. Then run `migrate_documents` from the old version to the new one, with `dry_run=true` first.
