---
section: action-required
cases: [1436]
packages: [wip-client]
---

### `@wip/client`'s types match the specs the services serve, and a test keeps them there

`@wip/client`'s types are written by hand, and nothing compared them with the
services' OpenAPI specs, so they fell behind the API. They now carry the fields
the services send or accept:

- **Requests:**
  - `CreateTerminologyRequest.terminology_id` and `CreateTermRequest.term_id`, for pre-assigned ids;
  - `UpdateNamespaceRequest.namespace_id`;
  - `DocumentQueryParams.template_version`;
  - `CsvExportQuery.namespace` and `BatchSyncRequest.namespace`.
- **Answers:**
  - `Namespace.actor_note`;
  - `RegistrySynonym.status` and `.merged_from`;
  - `RegistryLookupResponse.details`;
  - `id` and `details` on the grant results, and `id` on `AttachmentBulkResult`;
  - `SearchResponse.unmatched_template` and `EntityDetails.namespace`;
  - `NamespaceIntegritySummary.duplicate_document_ids`.

**Action:**
- `deactivateEntry`'s answer (`DeactivateEntryResult`) typed the entry's id as `entry_id`, which the Registry never sent. It is now `registry_id`, as the Registry sends it. Code that read `entry_id` always got `undefined`; read `registry_id`.
- `BackupRequest` does not gain the six retired export parameters (`include_inactive`, `skip_closure`, `skip_synonyms`, `latest_only`, `template_prefixes`, `dry_run`). The server refuses a backup request that sets any of them (400). If you build a backup request without the type, do not send them.

A new test, `libs/wip-client/tests/types-match-schemas.test.ts`, compares the field names of every exported object type with the schema component, or the operation's query parameters, that it describes in `schemas/*.json`, in both directions.
- The map in `tests/types-schema-map.ts` names each pairing, and every deliberate difference gives its reason (a field the client method takes as an argument, a retired parameter).
- A type that is new, unmapped and not client-only fails. So does a field either side gained, and an exception that no longer applies.
- Field types and optionality are not compared.
