---
section: fixes
cases: [1630]
---

### `wip://ponifs` and `wip://conventions` say which writes are bulk and which template changes version

The served resources said every write is bulk and answers 200, and that
every template update creates a new version. Neither holds:

- **Bulk:** only writes that create, update or delete entities are bulk:
  terminologies, terms, term relations, templates, documents, files, and the
  Registry's entries, synonyms, grants and attachments. They take an array
  and answer 200 with a status per item. Other writes are single-entity and
  answer with ordinary HTTP status codes: lifecycle actions (template
  activate, reactivate, cascade and endpoint widening; terminology restore),
  jobs (backup, restore, import, migrate, replay, maintenance passes), file
  upload and hard delete, namespaces and API keys.
- **Template versions:** a schema change creates a new version. A change to
  the reporting config only, and widening an edge type's endpoints, change
  the current version in place. A template re-post that differs only in
  reporting config answers `updated` with `is_new_version: false`.

The repo documents, the READMEs, the rule cards and the backend CLAUDE.md
template say the same now. Nothing in the platform's behaviour changed.
