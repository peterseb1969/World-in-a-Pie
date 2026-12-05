---
section: action-required
cases: [1289]
packages: [wip-auth, wip-archive, wip-toolkit]
---

### An identity path into an unpinned nested template is refused, and an unclassifiable identity path is reported as such

- **template-store** refuses an identity path that runs into a nested template with no pinned version (`reference_violation`, rule `unpinned_nested_template`), where it used to record the path as naming no referent.
- **document-store**'s validate-candidate agrees: a candidate with such a path fails with `identity_resolution_failed`.
- **wip-archive / wip-toolkit:** an identity path that cannot be classified is reported as such. Archive surgery refuses with a surgery error naming the path, instead of "identity would change (a fork)", and `inspect --target-version` records `identity_unclassifiable` for that path instead of counting the document as `identity_changed` / `identity_hash_stale`.
- **wip-auth** has a new public exception, `UnclassifiableIdentityPath` (`wip_auth.document_identity`), with a copy in wip-archive.

**Action:** a template version whose identity path reaches into a nested template, and that carries no `referent_identity_paths` (stored before the field existed), can no longer have documents written: every create or update fails with `identity_resolution_failed`. Save a new version of the template with the nested template's version pinned (`template_ref_version`), then run `migrate_documents` from the old version to the new one with `dry_run=true` first, which reports per document whether it can move. Any template whose identity field reaches into a nested template must pin that template's version before it is saved again.
