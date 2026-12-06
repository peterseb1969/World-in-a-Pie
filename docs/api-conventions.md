# API Conventions

All WIP services follow a consistent set of API conventions. This document is the single source of truth for patterns used across Registry, Def-Store, Template-Store, and Document-Store. Reporting-Sync and Ingest Gateway have additional patterns (SQL queries, async job submission) not covered here.

---

## Bulk-First: Entity Writes are Bulk

**Core principle: every write that creates, updates or deletes entities accepts a JSON array and returns a `BulkResponse`. Single operations are just `[item]`.**

The bulk doors cover terminologies, terms (create, update, deprecate, delete, merge), term relations, templates, documents, files (update, delete, reactivate), and the Registry's entries, synonyms, grants and attachments. There are no separate `/bulk` routes for them, so every client sees one contract.

Other writes are single-entity and answer with ordinary HTTP status codes: lifecycle actions (template activate, reactivate, cascade and endpoint widening; terminology restore), jobs (backup, restore, import, migrate, replay, maintenance passes), file upload and hard delete, namespaces, API keys and the system backup.

### Request Format

Every bulk POST (create), PUT (update), and DELETE endpoint accepts:

```
Body: List[ItemRequest]    (via FastAPI Body(...))
```

For creates and updates, each item is the entity payload. For deletes, each item has `id` (and optionally `force`):

```json
// POST /api/def-store/terminologies — create one
[{"value": "GENDER", "label": "Gender", "namespace": "wip"}]

// POST /api/def-store/terminologies — create multiple
[
  {"value": "GENDER", "label": "Gender", "namespace": "wip"},
  {"value": "COUNTRY", "label": "Country", "namespace": "wip"}
]

// PUT /api/template-store/templates — update (ID in body, not URL)
[{"template_id": "019abc...", "label": "Updated Label"}]

// DELETE /api/def-store/terminologies — delete
[{"id": "019abc..."}, {"id": "019def...", "force": true}]
```

### Response Format: `BulkResponse`

A bulk write answers HTTP 200 with its `BulkResponse` whenever it reached its items — an item that failed sits in `results` and does not change the status:

```json
{
  "results": [
    {
      "index": 0,
      "status": "created",
      "id": "019abc12-def3-7abc-..."
    },
    {
      "index": 1,
      "status": "error",
      "error": "Terminology with value 'GENDER' already exists"
    }
  ],
  "total": 2,
  "succeeded": 1,
  "failed": 1
}
```

**Fields:**

| Field | Type | Description |
|-------|------|-------------|
| `results` | `List[BulkResultItem]` | Per-item results, in same order as input |
| `total` | `int` | Total items processed |
| `succeeded` | `int` | Items that succeeded |
| `failed` | `int` | Items that failed |

**Per-item `BulkResultItem`:**

| Field | Type | Description |
|-------|------|-------------|
| `index` | `int` | Position in the input array |
| `status` | `str` | `"created"`, `"updated"`, `"unchanged"`, `"deleted"`, `"skipped"`, `"error"` |
| `id` | `str?` | Generated or existing entity ID |
| `error` | `str?` | Error message (when `status == "error"`) |
| `error_code` | `str?` | Machine-readable error code: always on an error row; a `skipped` row may carry one saying why it was skipped (e.g. `already_exists`). See the PATCH section below for the canonical code set. |

Services extend `BulkResultItem` with extra fields:

- **Template-Store** adds: `value`, `version`, `is_new_version`
- **Document-Store** adds: `document_id`, `identity_hash`, `version`, `is_new`, `warnings`

### Key Rules

1. **Always HTTP 200 for item outcomes** — errors are per-item in `results[i].status == "error"`, not HTTP status codes
2. **Never check HTTP status for an item's outcome** — on a bulk write, a duplicate, a failed validation, a missing referent, or an identifier in the item that names several entities (`ambiguous_reference`) is reported in that item, with its `error_code`, never as the request's status. A refused item is `status: "error"`. The failed validation reported here is the store's own check on the item's data. An item the request schema itself refuses — a wrong type, an unknown key, a model or field validator that fails — is not a per-item outcome: it makes the body malformed, and the whole request is refused with 422 before any item is written. Every bulk door that parses typed items answers this way: the body is parsed whole, before the handler runs. A duplicate that the endpoint leaves alone is `status: "skipped"` with `error_code: "already_exists"`, and a skip counts toward `succeeded`: that is how a create of two or more terms answers a duplicate, whatever `on_conflict` says, and how a term-relation create answers one (see "Terminology / term create with conflict validation" below). The status changes only when the request is refused as a whole, before any item is written (see [Status Codes](#status-codes)): a malformed body (422), a permission the caller lacks (403), an identifier in the path or query that names several entities (409), or a dependency that does not answer while the request's identifiers are resolved or its permissions checked (503). Document-store reports a permission refusal on the item instead of refusing the batch on four doors — `DELETE /documents`, `PATCH /files`, `DELETE /files` and `POST /files/reactivate` answer `forbidden` for that item and write the rest. Endpoints that are not bulk item writes (imports, migrations, backup jobs, namespace and API-key administration) answer their own refusals with a status, 409 included for something that already exists or a state conflict. An identifier none of whose listed bearers is [visible](#ambiguity-candidates-are-the-visible-bearers) to the caller is not reported as ambiguous: it answers as a miss, since naming the candidates would confirm those entities exist
3. **Updates use PUT with ID in the body** — `PUT /templates` with `[{"template_id": "...", ...}]`
4. **Deletes use DELETE with body** — `DELETE /terminologies` with `[{"id": "..."}]`
5. **GET endpoints are NOT bulk** — single-entity GET and paginated list GET stay as-is

---

## PATCH (Partial Update)

PATCH is the **partial-update** variant of bulk writes. Only `Document-Store` uses it today (`PATCH /api/document-store/documents`) — other services may adopt the same contract in future. The semantics below are the canonical WIP PATCH contract.

### Request Format

A JSON array of patch items:

```json
[
  { "document_id": "DOC-123", "patch": { "first_name": "Jane" } },
  { "document_id": "DOC-456", "patch": { "score": 92 }, "if_match": 3 }
]
```

**Item fields:**

| Field | Required | Description |
|-------|----------|-------------|
| `document_id` | yes | Canonical UUID or registered synonym — resolved before processing |
| `patch` | yes | RFC 7396 JSON Merge Patch applied to the entity's `data`. Pass `{}` for a metadata-only patch |
| `metadata_patch` | no | RFC 7396 JSON Merge Patch applied to the entity's `metadata.custom`. Platform-owned metadata (`warnings`, `source_system`) cannot be addressed. Omitted = metadata carries forward unchanged |
| `if_match` | no | Per-item optimistic concurrency control: pass the document's `revision`; if the document's revision != `if_match`, the item fails with `concurrency_conflict`. `revision` equals `version`, except on a `versioned: false` template, where each in-place write moves it on |

### RFC 7396 JSON Merge Patch Semantics

- Objects **deep-merge** with the existing data (recursively)
- Arrays are **replaced** wholesale (no per-element merging)
- `null` **deletes** the key from the merged result
- `null` on a required field fails validation for that item (error_code `validation_failed`)
- The same semantics apply to `metadata_patch` against `metadata.custom`
- Empty patch `{}` or a patch that results in no change (data **and** metadata) returns `status: "unchanged"` — no new version is created. The relationship constraint runs before this check, so an edge whose stored `source_ref` lies in another namespace is refused as `cross_namespace_relationship` even when the patch changes nothing

### Response Format

Standard `BulkResponse`, HTTP 200. Per-item `status` values:

| Status | Meaning |
|--------|---------|
| `updated` | New version created |
| `unchanged` | No-op (empty patch, or merged document is byte-identical) — version not bumped. Not the answer when the relationship constraint refuses the item first, which it does before this check (`cross_namespace_relationship`) |
| `error` | Item failed — `error_code` indicates the reason |

### Per-item `error_code`

Bulk-first endpoints extend `BulkResultItem` with an optional `error_code: str | None` field. It is always set when `status == "error"`, and it carries a machine-readable code so callers can branch on failure type without parsing message strings. A `skipped` row may carry one too, saying why it was skipped (`already_exists`): a skip is a success, so branch on `status`, never on whether `error_code` is present.

An identifier in a bulk item that several entities bear (a term, terminology, template, document or file value) is answered on every bulk door that resolves identifiers with `error_code: ambiguous_reference`, never written and never taken as "not found": `details.field` names the item's field, and `details.identifier`, `details.candidates`, `details.total` and `details.truncated` are what the 409 of a single-entity door carries. The rest of the batch proceeds; a document create with `continue_on_error=false` stops there as at any failing item. `details.candidates` lists the bearers [visible](#ambiguity-candidates-are-the-visible-bearers) to the caller: the others are dropped, and a value left with none is not answered as ambiguous but as a miss — the item is passed on unresolved and the door reports it as naming nothing, exactly as it reports a value no entity bears.

Codes defined by `PATCH /documents`:

| `error_code` | When |
|--------------|------|
| `not_found` | Document does not exist or has been soft-deleted, or lives in a namespace the caller cannot see (same text, so its existence is not confirmed) |
| `forbidden` | Caller can read the document's namespace but lacks write permission on it. `DELETE /documents`, `PATCH /files`, `DELETE /files` and `POST /files/reactivate` report these two refusals the same way, per item, while the rest of the batch proceeds; an authorization outage refuses the request whole (503) before any item is written |
| `identity_field_change` | Patch attempts to change a template-defined identity field — not allowed (a term or reference identity field changes only when it names a different referent; another alias of the same term is accepted) |
| `append_only` | Template has empty `identity_fields` (append-only) — the document has no logical identity, only a surrogate `document_id`, so it cannot be PATCHed. The error carries remediation: create a new document, or declare `identity_fields` on the template (CASE-478) |
| `concurrency_conflict` | `if_match` mismatch, or internal version race lost after retries |
| `validation_failed` | Merged document fails template validation |
| `reference_violation` | Reference validation failed: a reference crosses into a namespace the document's namespace may not reference, or, in an `isolation_mode: strict` namespace, one whose namespace the Registry cannot place. `details.rule` names which (`cross_namespace`, `unresolved_reference`), as on create |
| `registry_error` | The Registry could not be reached to check namespace isolation — the patch is refused rather than applied unchecked |
| `dependency_unavailable` | def-store or the template store could not answer while the merged document was validated (`details.dependency` names it) — the patch is refused, never applied with the check skipped |
| `internal_error` | Unexpected exception (logged with stack trace) |

Codes defined by template-store (`POST`, `PUT` and `DELETE /templates`). Where one code covers several rules, `details.rule` names the one that failed:

| `error_code` | When | `details.rule` (examples) |
|--------------|------|---------------------------|
| `validation_failed` | The template definition breaks an authoring rule | `field_name_unquotable`, `field_name_dotted`, `template_ref_version_required`, `reference_type_required`, `relationship_shape`, `full_text_indexed`, `metadata_in_declarative_slot`, `versioned_requires_identity`, `invalid_rename`, `extends_version_required`, `invalid_status`, `reporting_name_too_long` |
| `not_found` | The template (or version) named by the request does not exist | — |
| `already_exists` | The value is already taken: a concurrent create won the race (retry as an upsert), or a restore targets a value another template owns | `restore_conflict` |
| `reference_violation` | A reference in the definition does not resolve | `parent_not_found`, `pinned_version_missing`, `unresolved_reference`, `missing_parent` (an ancestor further up the pinned chain is gone), `unpinned_parent` |
| `cross_namespace_reference` | A reference crosses into a namespace the template's namespace may not reference | — |
| `identity_fields_immutable` | `identity_fields` differ from the existing template's | — |
| `immutable_property` | `value`, `usage`, `versioned`, `reporting.table_name` or the edge endpoint lists differ | `value`, `table_name` |
| `invalid_state` | The template's state forbids the operation | `not_draft`, `not_inactive`, `not_relationship`, `has_children`, `has_documents`, `documents_unverifiable`, `circular_inheritance`, `max_depth` (the pinned inheritance chain is deeper than 10), `deletion_mode_retain` |
| `invalid_request` | A request parameter is missing or invalid; also any otherwise uncategorised refusal | `version_required`, `sort_order`, `namespace_required` |
| `registry_error` | The Registry refused the item, or could not be reached while the item was written — to place a reference or check namespace isolation, or to record the item (the write is refused rather than let through unchecked). An outage refuses this item and every later one in the batch, as it does in document-store | `registry_unavailable`, `unreachable` (the caller's permission on a target namespace could not be read) |

Codes defined by def-store (terminologies, terms, term relations, merges). Its earlier codes — `already_exists`, `incompatible_config`, `invalid_names`, `name_collision`, `registry_entry_not_removed` and the reconcile codes — are unchanged:

| `error_code` | When | `details.rule` (examples) |
|--------------|------|---------------------------|
| `not_found` | The terminology, term or relation named by the request does not exist | — |
| `reference_violation` | A relation's source or target term does not exist in the namespace | `source_term_not_found`, `target_term_not_found` |
| `validation_failed` | A relation breaks a rule | `unknown_relation_type`, `self_relation` |
| `invalid_state` | The entity's state forbids the operation | `has_templates`, `dependencies_unverifiable`, `has_terms`, `not_active`, `deletion_mode_retain` |
| `invalid_request` | Any other refusal of the request (also an ambiguous unscoped value: `ambiguous_value`) | `ambiguous_value` |
| `registry_error` | The Registry refused or could not be reached | — |
| `internal_error` | A fault on the server's side | — |

Codes defined by document-store's create, delete and file writes (`PATCH` above has its own table; edge-type codes are below):

| `error_code` | When | `details.rule` (examples) |
|--------------|------|---------------------------|
| `validation_failed` | The document fails template validation; `details.errors` lists each field error with its own code (e.g. `identity_resolution_failed`, `ambiguous_term`) | — |
| `reference_violation` | A reference crosses into a namespace the document's namespace may not reference, or, in an `isolation_mode: strict` namespace, a reference whose namespace the Registry cannot place (the code `PATCH` reports for the same check) | `cross_namespace`; `unresolved_reference` when every refused reference is one the Registry could not place (each entry of `details.violations` carries its own kind: an unplaceable one names `rule: unresolved_reference`, a cross-namespace one carries `namespace` and no rule) |
| `not_found` | The document or file named by the request does not exist | — |
| `invalid_state` | The entity's state forbids the operation (`referenced`: a file, or a document hard delete, still referenced by documents; a document refusal lists them in `details.referrers` per namespace and template, and `force=true` deletes anyway, reporting them as `details.broken_references`) | `deletion_mode_retain`, `file_deleted`, `referenced`, `not_inactive`, `storage_disabled` |
| `synonym_conflict` | An inline synonym is registered to another entry (`on_synonym_conflict="fail"`) | — |
| `registry_error` | The Registry refused, or could not be reached (to check namespace isolation, to mint a file ID, or to resolve a reference) | `registry_unavailable` |
| `dependency_unavailable` | def-store or the template store could not answer while the document was validated (a term value on any field, a duration's unit, a term, terminology or template reference, the document's own, a nested, an array-item or a referenced document's template, or a reference field's subtypes); `details.dependency` names it. Never reported as a missing reference or a warning. A request without items answers 503 with the same code | — |
| `force_unsupported` | `force` sent on a document delete without `hard_delete` | — |
| `invalid_request` | The request item cannot be carried out as sent (`document_id_mismatch`: a `document_id` without `version` that is not the document the identity resolves to) | `document_id_mismatch` |
| `already_exists` | A pinned version (`document_id` + `version`) is already taken | `version_taken` |
| `identity_hash_stale` | Migrate: the document's stored identity hash is not the one its identity produces under the target version; `details.stored` / `details.expected` | — |
| `concurrency_conflict` | A concurrent write won: the version slot stayed taken after retries, or a `versioned: false` row was written, deleted or revived meanwhile. Send the item again | — |
| `internal_error` | A fault on the server's side | — |

Registry results keep their reason statuses (`already_exists`, `not_found`, `already_active`, …) — callers branch on them by value. An item whose status is `error` also carries a code:

| `error_code` | When | `details.rule` (examples) |
|--------------|------|---------------------------|
| `invalid_request` | The request is invalid: an unknown entity type (on writes, lookups, resolve and search alike), neither `entry_id` nor composite key, a synonym scoped outside its entry's namespace or entity type, merging an entry with itself or with one of another namespace or entity type, merging term entries outside def-store | `invalid_entity_type`, `synonym_scope_mismatch`, `self_merge`, `merge_scope_mismatch`, `terms_merge_in_def_store` |
| `not_found` | The namespace does not exist or is not active | `namespace` |
| `already_exists` | An `entry_id` already exists, or a composite key is claimed by another entry; on a merge, a key the deprecated entry would hand over is held by a third entry (`details.holder` names it; nothing is merged) | `key_claimed`, `key_held_elsewhere` |
| `synonym_conflict` | The synonym is registered under another entry | — |
| `invalid_state` | The entry's state forbids the operation | `not_reserved`, `no_identity`, `deletion_mode_retain` |
| `concurrency_conflict` | The entry changed concurrently | — |
| `internal_error` | A fault on the server's side | — |

Messages are unchanged and stay human-oriented; branch on the code. Every bulk-writing service's test suite enforces that each error item it builds names a code (`wip_auth.testing.assert_error_items_carry_codes`).

**New services adopting PATCH** should reuse the same set of codes where they apply and extend it with entity-specific codes only when necessary. Client libraries (`@wip/client`, MCP, WIP-Toolkit) expose `error_code` through their bulk-error types so callers can `instanceof`-check or switch on it.

### Key Rules (PATCH-specific)

1. **PATCH always creates a new version** on success — it is not an in-place mutation of the MongoDB document. The previous version stays in history. (Exception: a `versioned: false` template overwrites its single version in place; such a template must declare `identity_fields` — see rule 5.)
2. **PATCH cannot change identity fields** — attempting to do so fails with `identity_field_change`. Use POST to create a new entity under a different identity.
3. **PATCH preserves `template_version` and `identity_hash`** — the new version validates against the template version recorded on the document, not the latest template version.
4. **PATCH reuses existing NATS event types** — e.g., `EventType.DOCUMENT_UPDATED`. Reporting-sync and other downstream consumers need no changes.
5. **PATCH requires logical identity** — a template with empty `identity_fields` is append-only; its documents have only a surrogate `document_id`, not a logical identity, so PATCH is rejected with `append_only`. Relatedly, `versioned: false` requires non-empty `identity_fields` (rejected at template create *and* update), so the append-only + overwrite-in-place combination cannot exist. "Zero identity fields = no update path" therefore covers **both** the create/upsert path and PATCH (CASE-478).
6. **Metadata versions like data** — `metadata.custom` is non-identity document content. It never feeds the identity hash (a metadata delta cannot create or dedup a document), but a change to it is a change to the document: change detection on both the create/upsert path and PATCH compares `metadata.custom`, and a metadata-only delta produces a normal new version (`updated`), never a silent drop. On create/upsert, `metadata` omitted/`null` means "not addressed" — the existing custom metadata carries forward; a supplied object (including `{}`) replaces it wholesale. On PATCH, `metadata_patch` merges (RFC 7396) onto `metadata.custom`; omitted = carries forward. Genuinely mutable, history-free annotations belong in a `deletion_mode: "full"` namespace, not in metadata.

---

## Edge Types

An **edge type** is the schema for a class of relationships between documents (think `EMPLOYEE_MANAGES`, `ORDER_CONTAINS`, `EXPERIMENT_INPUT`). It is implemented as a template with `usage: "relationship"` — same storage as any other template, but a distinct conceptual layer with its own validation, query endpoints, and reporting columns. Throughout this section, "edge type" is the schema; "template" refers to the underlying storage. The full design lives at [`docs/design/document-relationships.md`](design/document-relationships.md).

Templates carry a `usage` annotation (`entity` (default), `reference`, `relationship`). Setting `usage: "relationship"` declares the template as an edge type. Use the `create_edge_type` MCP tool for the documented happy path; calling `create_template` with `usage: "relationship"` directly works as a power-user route.

### Edge-type creation constraints

When `usage == "relationship"`, template-store rejects the create unless **all** of the following hold (each violation surfaces as a per-item bulk error):

1. `source_templates: list[str]` is non-empty — template values allowed as the source endpoint.
2. `target_templates: list[str]` is non-empty — template values allowed as the target endpoint.
3. The edge type declares two reference fields named **exactly** `source_ref` and `target_ref` with `reference_type: "document"` and a `target_templates` list that matches the corresponding template-level list.

The field-name convention (`source_ref` / `target_ref`) is mandatory — query APIs, Mongo indexes, and reporting-sync all key on those names. Template-store validates the shape on every create.

`source_templates`, `target_templates`, `usage`, and `versioned` are **immutable** after creation. To change them, create a new template (with a new value).

### Document-write validation

On `create_document` (or `update_document`) against a `usage: "relationship"` template, document-store runs one extra check after standard validation:

| `error_code` | When |
|---|---|
| `cross_namespace_relationship` | `source_ref` resolves to a document in a different namespace than the relationship document. An edge lives in its **source's** namespace: write it there. `target_ref` may point into another namespace — that side follows the ordinary reference gates (the edge namespace's `isolation_mode` / `allowed_external_refs` outbound, the target namespace's `inbound_references` plus the writer's read). `allowed_external_refs` does **not** lift the `source_ref` rule: it lists what a namespace may reference outbound, not where its edges live. |

This code is the item's `error_code` on the one-item and the bulk create path alike; the `error` message still starts with the code for readers of the text. Branch on `error_code`.

Standard validation (template constraints, type checks, term resolution, reference resolution via Registry) runs first; the relationship check fires only after the references have resolved.

### `versioned: false` lifecycle

Set `versioned: false` on an edge type to make updates **overwrite in place** instead of creating new versions. Documents under such an edge type stay at `version: 1` forever; the document_id is stable, but no history is preserved.

This is the right shape for relationships where the edge identity matters but its history doesn't (e.g., "monster has spell" in a bestiary). The version stays 1, so it cannot be the write token: every document carries `revision`, which each in-place write (PATCH, POST overwrite, a restore merge) moves on. Pass it as `if_match` on PATCH; the write is conditional on it, so of two writers holding the same revision one wins and the other gets `concurrency_conflict`. Strongly recommended for high-write workloads.

`versioned` defaults to `true` (standard versioning) and is immutable after edge-type creation.

### Query endpoints

Two GET endpoints expose the relationship graph from a seed document. Both require `read` permission on the seed's namespace.

#### `GET /api/document-store/documents/{id}/relationships`

Returns relationship documents pointing at or from `{id}`. Backed by lazy Mongo indexes on `(template_id, data.source_ref)` and `(template_id, data.target_ref)`.

| Query parameter | Values | Default |
|---|---|---|
| `direction` | `incoming` \| `outgoing` \| `both` | `both` |
| `template` | comma-separated edge type values | all edge types |
| `namespace` | namespace prefix | the seed document's namespace |
| `active_only` | `true` \| `false` | `true` |
| `page`, `page_size` | standard pagination | 1, 50 (max 500) |

Response: `DocumentListResponse` (same shape as `list_documents`). Endpoints are not auto-resolved — caller follows refs.

#### `GET /api/document-store/documents/{id}/traverse`

BFS expansion through relationship documents from `{id}`. At each hop, finds relationship documents touching the current frontier and adds the *other* endpoint document_ids to the next frontier. Visited documents are skipped (cycles terminate).

| Query parameter | Values | Default |
|---|---|---|
| `depth` | 1..**10** (hard cap) | 1 |
| `types` | comma-separated edge type values | all |
| `direction` | `outgoing` \| `incoming` \| `both` | `outgoing` |
| `namespace` | namespace prefix | the seed document's namespace |

**Safety bounds:** `depth` is capped at 10 by FastAPI request validation; the response also fires a `truncated: true` flag if the BFS hits the internal `max_nodes=1000` ceiling. Anything deeper or wider is an analytical query that belongs in the Postgres reporting layer (`run_report_query`).

The MongoDB-only invariant holds: both endpoints work with reporting-sync stopped. Postgres `source_ref_id` / `target_ref_id` columns (added by reporting-sync for edge types) are an analytics convenience, not a functional dependency.

---

## Idempotent Bootstrap

App bootstrap scripts need to provision a namespace and a set of templates against any WIP instance and re-run cleanly. Two endpoints support this directly so callers don't have to fake idempotency with `GET → 404 → POST` dances.

### Namespace upsert — `PUT /api/registry/namespaces/{prefix}`

`PUT` is an upsert: it creates the namespace on missing and updates it when present. Any field omitted from the body uses the platform default on create (`isolation_mode='open'`, `inbound_references='closed'`, `deletion_mode='retain'`, `description=''`, `allowed_external_refs=[]`, `id_config=null`). On update, only fields explicitly supplied are touched.

```python
client.registry.upsert_namespace("my-app", {
    "description": "My App namespace",
    "isolation_mode": "strict",
})
```

The response is always `200 OK` with the resulting `NamespaceResponse`. Calling it twice with the same body is a no-op on the second call.

**Safety guards on `deletion_mode`** (mirror the narrow PATCH route at `/api/registry/namespaces/{prefix}`):

- The `wip` default namespace cannot be flipped to `full`. Returns 400.
- Flipping an existing namespace from `retain` to `full` requires `confirm_enable_deletion=true` in the body. Without it, the registry returns 400.
- Creating a new namespace with `deletion_mode='full'` is allowed directly (no transition to confirm).

### Template create is an upsert — `POST /api/template-store/templates`

The template's identity is its name: creating an existing `(namespace, value)`
is a **version event**, mirroring the document upsert (same identity → new
version). Per item:

| Situation | Status | Notes |
|-----------|--------|-------|
| New `(namespace, value)` | `created` | Version 1. |
| Fully identical re-post | `unchanged` | Same `id`/`version` as existing — the idempotent bootstrap re-run, no query parameter needed. `details` carries the (empty) diff. |
| Any difference (schema or label/description/metadata) | `updated` | `is_new_version: true`, `version: N+1`. `details` carries the structured diff (`added_optional`, `added_required`, `removed`, `changed_type`, `made_required`, `modified_existing`, `default_value_changed` — a default alone, never blocking — and `parent_changed`, set when the version inherits from another parent or parent version, which withholds the migration verdict: `eligible: null`) **plus** `impact` (live-document counts per version and non-empty counts for dropped fields, from document-store; explicit `status: "unavailable"` if unreachable — never a silent zero) and `migration` (an eligibility verdict: additive/rename-only or dropped-but-empty → eligible; type changes, newly-required, or modified fields → app decision; pointer to the `migrate_documents` dry-run). |
| Identity-bearing / immutable difference | `error` | `identity_fields` differ → `error_code: "identity_fields_immutable"` (changing identity is a **fork** — declare a new template value); `usage` / `versioned` / `reporting.table_name` / edge endpoint lists differ → `error_code: "immutable_property"`. |

Versioning is loud, never blocking: read the per-item `status` and `details`.
The `on_conflict` query parameter is **deprecated** — still accepted
(`error` | `validate`) but no longer selects behavior; every create upserts.

Two companion capabilities for schema evolution:

- **Declared renames** — a new version may declare `renames: {new_field: old_field}`
  (validated: the old field existed in the previous version and is gone, the new
  one is declared and new, types match, identity fields excluded). A declared
  rename migrates losslessly — `migrate_documents` re-keys the data before
  target validation — where an undeclared rename is indistinguishable from
  drop+add and fails migration with `unknown_field`.
- **Candidate dry-run** — `POST /api/document-store/validation/validate-candidate`
  validates documents (a sample of an existing template's most recent active
  docs, or explicit payloads) against an **inline** candidate definition:
  "would my documents still validate against this draft?" answered with zero
  persistence — no throwaway draft versions. Companion read:
  `GET /api/document-store/documents/impact-stats` returns the per-version and
  per-field live-document counts on demand.

### Terminology / term create with conflict validation (CASE-465)

`POST /api/def-store/terminologies` and the **single-item** path of `POST /api/def-store/terminologies/{id}/terms` accept the same `on_conflict` query parameter (also exposed on the `create_terminology`, `create_terminologies_bulk`, and `create_terms` MCP tools):

| Mode | Behavior on duplicate value |
|------|------------------------------|
| `error` (default) | Per-item `status: "error"` with `error_code: "already_exists"`. Message text unchanged — backwards compatible, but callers can now branch on the code. |
| `validate` | Identical config → `unchanged` (returns the existing ID); any config difference → `error` with `error_code: "incompatible_config"`, `details: {changed: [field names]}`. |

There is deliberately no "compatible update" tier for terminologies — terminology config changes (e.g. `mutable`) have their own rules and a bootstrap should never absorb config drift silently. Compared fields: terminologies — `label`, `description`, `case_sensitive`, `allow_multiple`, `mutable`, `unique_names`, `metadata`; terms — `label` (effective: defaults to `value`), `names` (as a set: the same names in another order are no change; legacy `aliases`/`translations` in the request are folded into names before comparing), `description`, `sort_order`, `parent_term_id`, `metadata`.

Bulk term creates (2+ items) skip duplicates regardless of `on_conflict` (`status: "skipped"`, `error_code: "already_exists"`, no `error` — a skip is not a failure), and duplicate term relations are skipped the same way (an inactive duplicate is reactivated). `unchanged` and `skipped` both count toward `succeeded` — a re-run of a bootstrap that uses `on_conflict=validate` reports success end to end.

```typescript
import { WipBulkItemError } from '@wip/client'

try {
  await client.templateStore.createTemplate(personDef, { onConflict: 'validate' })
} catch (e) {
  // Pure schema drift is a loud version event (inspect the result details), NOT
  // an error. Only identity-bearing or immutable-property differences reject:
  if (e instanceof WipBulkItemError &&
      (e.errorCode === 'immutable_property' || e.errorCode === 'identity_fields_immutable')) {
    console.error('PERSON template immutable-property change:', e.details)
    process.exit(1)
  }
  throw e
}
```

---

## Client Code Examples

### Python (WIP-Toolkit / scripts)

```python
from wip_toolkit.client import WIPClient, WIPClientError

client = WIPClient(config)

# Create a terminology
result = client.post("def-store", "/terminologies", json=[{
    "value": "GENDER",
    "label": "Gender",
    "namespace": "wip",
}])
r = result["results"][0]
if r["status"] == "created":
    terminology_id = r["id"]
elif r["status"] == "error" and "already exists" in r.get("error", ""):
    print("Skipped — already exists")
else:
    raise RuntimeError(f"Failed: {r.get('error')}")

# Update a template
result = client.put("template-store", "/templates", json=[{
    "template_id": template_id,
    "label": "Updated Label",
}])
r = result["results"][0]
if r["status"] == "error":
    raise RuntimeError(r["error"])

# Delete terminologies — bulk deletes use HTTP DELETE with a JSON body
# (matching Key Rule 4 and the @router.delete routes every store exposes).
# WIPClient has no delete() helper yet, so issue the request directly:
import httpx

resp = httpx.request(
    "DELETE",
    f"{base_url}/api/def-store/terminologies",
    json=[{"id": tid1}, {"id": tid2, "force": True}],
    headers={"X-API-Key": api_key},
)
for r in resp.json()["results"]:
    if r["status"] == "error":
        print(f"Failed to delete item {r['index']}: {r['error']}")
```

> **DELETE with a JSON body?** Yes — it is unusual but well-defined, every
> WIP store routes bulk deletes as `@router.delete` with a `List[...]` body,
> and the response is the same BulkResponse envelope as every other write.
> (An earlier revision of this example used POST for deletes; the platform
> never did.)

### TypeScript (WIP Console UI)

The UI wraps bulk operations with convenience helpers:

```typescript
// api/client.ts — base helpers

protected async bulkWrite<T>(
  method: 'post' | 'put' | 'delete',
  url: string,
  items: T[]
): Promise<BulkResponse> {
  const response = await this.client.request<BulkResponse>({
    method,
    url,
    data: items,
  })
  return response.data
}

protected async bulkWriteOne<T>(
  method: 'post' | 'put' | 'delete',
  url: string,
  item: T
): Promise<BulkResultItem> {
  const resp = await this.bulkWrite(method, url, [item])
  const result = resp.results[0]
  if (result.status === 'error') {
    throw new Error(result.error || 'Operation failed')
  }
  return result
}
```

**Usage in API client methods:**

```typescript
// Create one terminology — wraps in array, unwraps single result
async createTerminology(data: CreateTerminologyRequest): Promise<BulkResultItem> {
  return this.bulkWriteOne('post', '/terminologies', data)
}

// Update one template — ID in body
async updateTemplate(data: UpdateTemplateRequest): Promise<BulkResultItem> {
  return this.bulkWriteOne('put', '/templates', data)
}

// Delete one term
async deleteTerm(id: string): Promise<BulkResultItem> {
  return this.bulkWriteOne('delete', '/terms', { id })
}
```

**Usage in stores (unwrap + re-fetch):**

```typescript
// stores/terminology.ts
async createTerminology(data: CreateTerminologyRequest) {
  const result = await defStoreClient.createTerminology(data)
  // Re-fetch the full entity after creation
  return await defStoreClient.getTerminology(result.id!)
}
```

### Common Mistake: Checking HTTP Status Codes

```python
# WRONG — a bulk write answers its items at HTTP 200, so a failing item
# never raises; and a duplicate on this door is one of those items
try:
    result = client.post("def-store", "/terminologies", json=[payload])
except WIPClientError as e:
    if e.status_code == 409:  # not how this door reports a duplicate: this NEVER fires!
        print("Duplicate")

# CORRECT — check per-item result status
result = client.post("def-store", "/terminologies", json=[payload])
r = result["results"][0]
if r["status"] == "error" and "already exists" in r.get("error", ""):
    print("Duplicate")
```

---

## Pagination

List endpoints share a uniform pagination shape:

| Parameter | Default | Maximum | Description |
|-----------|---------|---------|-------------|
| `page` | 1 | — | Page number (1-based) |
| `page_size` | 50 | 1000 | Items per page |

Two deliberate deviations: `GET /documents/{id}/relationships` caps `page_size` at **500** (with `include=peers` each row fans out into a peer-document projection, so a page is not a flat single-collection scan), and the table view defaults to **100** rows per page (cheap flat projections on a spreadsheet-like surface).

All list responses include:

```json
{
  "items": [...],
  "total": 150,
  "page": 1,
  "page_size": 50,
  "pages": 3
}
```

The `pages` field is computed as `ceil(total / page_size)`.

---

## Synonym Resolution

All service APIs accept **human-readable synonyms** wherever a canonical ID (UUID) is expected. This is transparent — callers can use either form interchangeably.

### How It Works

When a non-UUID identifier is passed (e.g., `template_id="PATIENT"` instead of `template_id="019abc..."`), the service resolves it via the Registry's synonym lookup before processing. Canonical UUIDs pass through without any Registry call.

Resolution happens at the API boundary (in the service's route handler) using `resolve_entity_id()` from `wip-auth`. Reads use a 30-second TTL cache to minimise latency for repeated lookups; writes always ask the Registry.

### Supported ID Fields

| Service | Fields that accept synonyms |
|---------|-----------------------------|
| **Def-Store** | `terminology_id` in term endpoints |
| **Template-Store** | `terminology_ref`, `template_ref`, `target_templates`, `target_terminologies` in template fields |
| **Document-Store** | `template_id` in document creation and the by-identity lookup; `document_id` in PATCH, the relationships, and traverse endpoints (accepts a registered synonym) |

### Term Addressing Is Strict

A term's identity is the tuple (namespace, terminology, value). Term
endpoints accept exactly three identifier forms:

```
0190b000-…                     → canonical UUID
wip:STATUS:approved            → fully qualified ns:terminology:value
                                 (split on the first two colons — the value
                                 keeps any colons it contains)
terminology=STATUS + approved  → field form: the identifier is the raw
                                 value, treated as opaque, never colon-parsed
```

In the field form, `terminology` may be the terminology's id, `ns:VALUE`,
or its bare value. A bare value is read in the request's namespace; the id
and `ns:VALUE` name their own namespace, so they need no `?namespace=`. The
same holds for `terminology` on `GET /terms/search`.

The 2-part `TERMINOLOGY:VALUE` shorthand (`STATUS:approved`) is
**rejected with 422** on every term endpoint, reads and writes alike: a
value that itself contains `:` (OBO ids like `GO:0000278`) is
indistinguishable from it, so the shorthand can silently resolve a term
in the wrong terminology. Prefer the field form when addressing terms by
value. Other entity types keep their `NS:VALUE` qualified form — this
carve-out is term-specific.

### Cross-Namespace References: Two Gates

A reference into another namespace passes two gates, one set by each side:

- **Outbound**: the referencing namespace's `isolation_mode`. `open` (the
  default) may reference any namespace; `strict` only itself and its
  `allowed_external_refs` (`wip` is not added automatically).
- **Inbound**: the referenced namespace's `inbound_references`. `closed` (the
  default) accepts a reference only from a writer whose key can read it; `open`
  accepts any writer, unless the namespace is locked for deletion. `wip` is always open.

A refused reference reads exactly like one whose target does not exist
(`validation_failed` with `reference_not_found` on documents,
`reference_violation` / `unresolved_reference` on templates): a closed
namespace does not confirm its entities to a writer who cannot read it.

Only references a write **adds** are checked. One the document's or template's
previous version already held carries over unchecked, so the entity stays
updatable after its writer loses read on the target's namespace. That exemption
is a write's alone: a door that only selects (a filter such as `template_id` or
`extends`, a file's `allowed_templates` on upload or update) judges each
identifier by the inbound gate at the time of the call. After a key loses read
on a closed namespace, a filter that resolves the identifier in a namespace —
an `NS:VALUE`, or an id with `?namespace=` or a single-namespace key — answers
404 for a template its own documents still carry, and a file update that keeps
such an `allowed_templates` entry is refused.

Which doors follow the inbound gate and which need read on the entity's own
namespace is listed in the MCP resource `wip://conventions` ("A hidden entity
reads as unknown"); `docs/WIP_PoNIFs.md` §9 covers the trap.

### Bare Values Never Cross a Namespace

For terminologies, templates and documents, the identifier alone decides
which namespace is searched, independently of what `allowed_external_refs`
permits:

```
KB_TOPIC        → the CALLER'S OWN namespace, always — never a permitted one
kb:KB_TOPIC     → namespace `kb`, explicitly; the only value form that crosses
0190b000-…      → canonical UUID; needs no namespace, crosses freely
```

`allowed_external_refs` decides *whether* a namespace may be referenced. The
identifier decides *which* namespace is meant. Both must agree, and a bare
value never falls back to a permitted namespace — so a template in `library`
declaring `array_terminology_ref: "KB_TOPIC"` fails even when `library`
permits `kb` and `kb` defines `KB_TOPIC`. Write `"kb:KB_TOPIC"`.

The strictness is deliberate: with two permitted namespaces both defining a
value, a bare value would be ambiguous. The explicit prefix removes the
ambiguity instead of guessing.

Note this bites at **template creation**, not document creation: resolving an
identifier to a canonical id happens when the template is written, and an
unresolvable reference fails that write outright. Existence-and-active
validation of the referent is the separate, later step that runs at document
creation.

**Seeds should not hardcode the prefix.** A namespace name is
deployment-configurable, so a literal `kb:` is as unportable as a literal
UUID. Substitute it from the app's own configuration at bootstrap.

### Best-Effort Semantics

Where an endpoint has a value-based fallback, resolution is **best-effort** about *misses*: if the synonym is not found, or no namespace context can be determined (multi-namespace key with `namespace` omitted), the raw value passes through unchanged. Namespace context comes from the `namespace` parameter, or implicitly from single-namespace API keys. This means:

- Existing code using canonical UUIDs continues to work unchanged
- Invalid synonyms are caught by downstream validation (e.g., "template not found"), not by the resolve layer

It is never best-effort about an **outage**. If the Registry does not answer (unreachable, timed out, or an error status) while an identifier is being resolved, nothing is answered as "not found", nothing is passed on unresolved, and nothing is cached. Registry down means WIP down. How the refusal reads depends on when the dependency was asked, not where the identifier sits. A request's own identifiers are resolved, and the caller's permissions checked, before any item is written: those in the path or query, and each item's identity id (`template_id`, `document_id`, `id`), which every store resolves for the whole batch in one pre-pass. An outage there fails the whole request with **503** and `error_code: "registry_unavailable"`, and nothing is written. Work done for one item *while it is written* refuses only that item, inside the 200, and the items before it stand: Registry work (recording its entry or synonyms, a referrer read check, a reference gate's isolation lookup) answers `error_code: "registry_error"`, and a peer store that did not answer while an item was written — def-store for a term value, template-store for a nested, referenced or inherited template — is refused as `dependency_unavailable` with `details.dependency` naming the peer that went silent. That code is Document-Store's, since Document-Store is the store that asks those peers; Template-Store emits no such code, and names the dependency that failed as its own: a Registry that did not answer is `registry_error` on the item, and a def-store that did not answer is the `unverifiable` finding that keeps a definition from validating or activating. Both stores add `details.rule: "registry_unavailable"` where they can tell an outage from a refusal, so a dependency that went silent is never read as the caller's own request being rejected, and a dependency that stops answering part-way is remembered for the rest of the batch, so the items after it are refused with the same outage instead of each paying another timeout. That is what makes **a 503 mean nothing was written** on every bulk write: once a batch has written anything, it answers 200 and says per item what did not happen. An identifier in the path or query that names several entities is **409** with its candidates (`detail.candidates`, `detail.total`); one inside an item of a bulk write refuses that item as `ambiguous_reference`, naming the candidates. Pick one by canonical ID or a qualified value. Def-store's own by-value fallback is the exception to the 409: with no namespace given and the value present in several of the namespaces searched, it answers **400** with a `detail` naming those namespaces and no candidate list, because that ambiguity is among def-store's rows rather than on the Registry's bearer list. Pass `namespace`. Only bearers [visible](#ambiguity-candidates-are-the-visible-bearers) to the caller count: the others are dropped, and an identifier none of whose listed bearers is visible is a miss rather than an ambiguity — **404** on a single-entity door, the door's own not-found refusal on a bulk item — because naming a candidate would confirm the entity exists. The Registry lists at most 10 candidates and `truncated` says when it cut the list short, so that miss is an answer about the bearers listed, not about every bearer the value has.

### Ambiguity Candidates Are the Visible Bearers

An ambiguity names its candidates (their canonical ids, the keys that carried the value, their namespaces), so it lists only the bearers **visible** to the caller. A bearer is visible when its namespace is `wip`, the caller can read it, or it accepts references from every writer (`inbound_references: open`, and not locked for deletion). That is the inbound gate's rule ([Cross-Namespace References: Two Gates](#cross-namespace-references-two-gates)). The single-entity 409, a bulk item's `ambiguous_reference` and a store's reference check all apply it. A door that searches by value for the entity it returns (def-store's terminology GET by value, the Registry's own lookup) searches only namespaces the caller can read, so its ambiguity names only readable bearers. A bearer in any other namespace is dropped, and an identifier left with none is a miss rather than an ambiguity, because naming a candidate would confirm the entity exists. A store's reference door also lists a bearer in the namespace being written, or one the written entity already references, since its inbound gate lets those through. A listed candidate is not thereby readable: a door that fetches an entity by its id still needs read on its namespace.

### Auto-Synonyms

Services automatically register synonyms when entities are created:

| Entity | Auto-synonym composite key |
|--------|---------------------------|
| Terminology | `{"ns": namespace, "type": "terminology", "value": "STATUS"}` |
| Term | `{"ns": namespace, "type": "term", "terminology": "STATUS", "value": "approved"}` |
| Template | `{"ns": namespace, "type": "template", "value": "PATIENT"}` |
| Document (with identity) | `{"ns": namespace, "type": "document", "template": "PATIENT", "identity_hash": "abc..."}` |

Auto-synonym registration is fire-and-forget — failures are logged but don't block entity creation.

For details, see `docs/design/universal-synonym-resolution.md`.

---

## Status Codes

| Code | When |
|------|------|
| **200** | A read that succeeded, and a bulk write that reached its items — whether every item succeeded or not, since an item outcome sits in `BulkResponse.results`; and any verdict a check reached, whole or partial (see [Verdicts](#verdicts-a-check-that-could-not-run-everything)) |
| **202** | A job accepted, not finished: `POST /api/document-store/import`, the three `POST /api/document-store/backup/namespaces/{namespace}/…` submits (`backup`, `restore`, `validate`), and `POST /api/document-store/backup/jobs/{job_id}/restore`. The body is the job snapshot, to poll |
| **204** | `DELETE /api/document-store/backup/jobs/{job_id}`: the job is gone, with its archive when it had one, and the response has no body |
| **401** | Missing or invalid authentication |
| **403** | Authenticated, but the caller lacks the permission the endpoint needs — on the namespace named by the request, or the privileged groups. Document-store answers a permission refusal per item on `DELETE /documents`, `PATCH /files`, `DELETE /files` and `POST /files/reactivate` (`error_code: "forbidden"`, the rest of the batch written); an authorization check that could not be made at all is a 503, never a 403 |
| **404** | Entity not found (GET by ID); or an identifier that names several entities, none of them listed in a namespace [visible](#ambiguity-candidates-are-the-visible-bearers) to the caller — an ambiguity the caller cannot see answers as a miss |
| **409** | An identifier in the path or query names several entities, at least one of them [visible](#ambiguity-candidates-are-the-visible-bearers) to the caller (`detail.candidates`, which omit the others); or, on an endpoint that is not a bulk item write (import, migrate, backup jobs, namespace and key administration), the thing already exists or its state forbids the operation (e.g., a namespace locked for deletion, a backup job not finished). One door answers an ambiguity with **400** instead: def-store's by-value fallback, where no namespace was given and the value is present in several of the caller's readable namespaces, refuses with `detail` naming those namespaces — pass `namespace` (that lookup reads def-store's own rows, not the Registry's bearer list) |
| **422** | Invalid request body (validation error from FastAPI) |
| **502** | The Registry refused an operation a route depends on (`Registry error: …`, e.g., Template-Store, Def-Store), or the object store refused a file hard delete (the file record is kept) |
| **503** | Refused before the work: the Registry did not answer (`error_code: "registry_unavailable"`), another service or store the request needed did not answer (`error_code: "dependency_unavailable"`, with `dependency` naming it beside `detail`), the authorization check could not be made, or one of this service's own subsystems is unusable — file storage disabled, archive storage unreachable, key management uninitialised — which those routes say in `detail` alone. Retry. A refusal raised in the authentication layer (a saturated key-check queue, runtime keys past their refresh deadline) likewise carries `detail` only and no `error_code`. On a bulk item write a 503 additionally means nothing was written, because a dependency that stops answering part-way is latched into per-item refusals; a synonym-lifecycle reconcile pass is the exception — one that stops part-way answers 503 with the `report` of what it had already applied. A check that ran but could not look at everything is **not** a 503; see [Verdicts](#verdicts-a-check-that-could-not-run-everything) |

**Note:** No bulk write endpoint returns 201 — its results arrive at 200, per item, in `BulkResponse.results[i].status`, and a per-item failure never changes the HTTP status. The one 201 in the services is `POST /api/registry/api-keys`, a single-object route. A 403, 409 or 503 refuses the request as a whole. **On a bulk item write a 503 means nothing was written**: a dependency that stops answering part-way through a batch is latched into per-item refusals (`registry_error`, `details.rule: registry_unavailable`), so a batch that wrote some of its items answers 200 and says which items did not run.

**Health and readiness answer 503 outside the served specs.** `/health`, `/api/<svc>/health` and `/ready` on the Registry, Def-Store, Template-Store and Document-Store, and `/health` on Reporting-Sync, answer **503** when the service cannot serve (the `/health` body says which dependency is down; `/ready` answers `{"detail": {"ready": false}}`). The OpenAPI specs in `schemas/` declare only their 200 response. A probe treats any status other than 200 as unhealthy, and reads the body for the reason. A `GET /health/integrity` scan is **not** a probe and does not follow this: it answers at 200, whatever it found or failed to check.

---

## Verdicts: A Check That Could Not Run Everything

Two answers look alike on the status line and mean opposite things: *this
request was refused, nothing happened, try again* and *this check ran and could
not look at everything*. They travel differently, on purpose:

| | what happened | status | what a caller does |
|---|---|---|---|
| **Refused** | The service did not do the work: its own storage is down, the Registry it must ask before writing did not answer, the body is malformed | 4xx / **503** | nothing was written, there is no verdict; a 503 is retried |
| **Checked partially** | The service did the work; something it needed to look at did not answer, or a limit cut the scan short | **200** | read the body: the verdict is `incomplete`, and what went unchecked is named in it |

**A verdict travels at 200.** A scan that found orphans *and* could not check
every reference answers 200 with its findings and its unchecked references. The
scan answered — the failure belongs to a peer, and a store's `/health` already
names a peer's state in the body at 200 for the same reason (only its own
storage answers 503). So a 503 from a scan endpoint means **no verdict at all**,
which is the only reading under which retrying it is correct: `@wip/client`
retries GETs on 502/503/504, and a scan that answered must not be re-run.

**One status domain.** A scan's own verdict is `healthy`, `warning`, `error` or
`incomplete`. `incomplete` says: what I looked at is as reported, and some of
what I should have looked at I could not. A caller-supplied limit is a different
kind of short and is said separately: Template-Store's scan carries
`summary.truncated`, and the aggregate names the service in
`services_truncated`. Document-Store has no such field — the aggregate works the
limit out for it, from `summary.documents_checked` falling short of
`summary.total_documents`. Either way: everything inside the window was checked,
the rest was never scanned.

| Surface | the verdict | what went unchecked |
|---|---|---|
| Template-Store `GET /health/integrity` | `status` | `checks_skipped[]` (one entry per reference) and `summary.checks_skipped` |
| Document-Store `GET /health/integrity` | `status` | `summary.checks_not_run`, counted by `"<check>:<service>"` |
| Reporting-Sync `GET /health/integrity` | `status` (`partial` when a store gave no verdict at all) | `services_incomplete` (answered, not everything checked) · `services_truncated` (limit cut it short) · `services_unavailable` (no verdict arrived) |

**A check the caller switched off is not an unchecked one.**
`check_term_refs=false` (on a scan, or on a namespace validation job),
`check_identity=false` (on a validation job) and a `limit` are what the caller
asked for: none of them makes a store's own verdict `incomplete`. There
`incomplete` fires only for a check that got no settled answer — a dependency
that did not answer, or a reference that came back ambiguous, which
Template-Store also records as skipped because which referent was meant is not
something its scan can settle — and `truncated` only for a limit that left rows
unscanned, so a reader holding one answer can tell *not asked* from *not
scanned* from *could not look*, which is the distinction that decides whether a
clean-looking result is trustworthy. The aggregate has no `truncated` field of
its own, so it folds a store's short scan into that verdict instead: a service
named in `services_truncated` leaves the overall status `incomplete` rather than
`healthy`, though a finding, or a store that gave no verdict, still outranks it.

**And the answer says what was not asked.** The distinction needs something in the
response to carry it, so a scan echoes the checks its request disabled:
`summary.checks_disabled` on a Document-Store scan, and on a namespace validation
job's record (`result.summary.checks_disabled`), naming them by the same `<check>`
vocabulary `checks_not_run` uses (`term_reference`, `identity_hash`).
Reporting-Sync's aggregate mirrors what its stores report in `checks_disabled` —
and a store that predates the field reports nothing, so an empty list there says
no store named a disabled check, not that this run scanned everything.
`healthy` with `checks_disabled: ["term_reference"]` therefore reads: nothing was
found among what this run looked at, and term references were not among it — which
is not the same statement a full scan makes with the same verdict. It is a record
of the request, never a finding: it changes no status and joins no
`services_*` list, which stay about what could not be checked. A `limit` is
carried by `truncated` / `services_truncated` instead, since that already says
where the scan stopped. Template-Store's scan takes no check flag, so it never
reports a disabled check.

**Readers fold a verdict whatever status it arrives on.** Never discard a
parseable body because the status was not 200: during a rolling upgrade a store
may still answer a partial scan at 503, and its findings are exactly what the
caller wanted. No-verdict means nothing readable came back — no response, a body
that is not JSON, or a body with no verdict in it (`status` and `summary`) — and
only then is the service named unavailable. An empty `{}` at 200 is no verdict,
and never reads as a clean scan.

---

## Authentication

Every route but the probes requires authentication. The probes, served without a credential, are `/`, `/health`, `/ready`, `/livez`, `/docs`, `/redoc`, `/openapi.json`, each service's own `/api/<svc>/health`, and the service root `/api/<svc>/` (its service-info body; anything deeper under `/api/` is credential-checked). For what the probes answer, see [Status Codes](#status-codes):

- **API Key:** `X-API-Key: <key>` header
- **JWT:** `Authorization: Bearer <token>` header
- **Dual mode:** Either method accepted (configured via `WIP_AUTH_MODE`)

**Namespace scoping:** API keys for non-privileged accounts must include a `namespaces` field listing accessible namespace prefixes. Keys without namespace scoping that are not in `wip-admins` or `wip-services` groups have no access — all namespaces appear as 404 (the namespace's existence is not leaked). See `docs/authentication.md` for details.

**Implicit namespace derivation:** When an API key is scoped to exactly one namespace and the caller omits the `namespace` query parameter, the server derives namespace from the key's scope automatically. A key scoped to exactly one namespace plus `wip` derives that one namespace when its permission on `wip` is read; the services ask the Registry (cached like any permission read, 503 when it cannot answer), so a grant made through the API counts. A key holding write or admin on `wip` derives nothing: omitting `namespace` would otherwise pick between two namespaces it can write. This enables synonym resolution without requiring `namespace` on every request. Multi-namespace keys must still provide `namespace` explicitly; omitting it means synonym resolution cannot determine context and raw values pass through unresolved.

---

## Soft Deletion

Data is never physically deleted. All delete operations set `status: "inactive"`. Entities can be restored via dedicated restore endpoints (e.g., `POST /terminologies/{id}/restore`).

**Exception: Files.** Binary files stored in the object store (Garage) support a two-step purge: soft-delete (`DELETE /files` → sets status to `inactive`) followed by hard-delete (`DELETE /files/{id}/hard` → permanently removes from storage and database). Hard-delete only works on files already in `inactive` status, and is refused (409) while a document still references the file and (502) when the object store refuses to delete the bytes — the record is then kept, inactive. This exists because binary storage has real cost, unlike soft-deleted MongoDB documents which are negligible.

**Files come back two ways.** `POST /files/reactivate` (bulk, `[{id}]`) returns soft-deleted files to service under the same `file_id`: per item `reactivated`, or `unchanged` for a file that was not inactive; `invalid_state` with `details.rule: storage_missing` when the object store no longer holds the bytes. Uploading a soft-deleted file's bytes again (`POST /files`) revives it too — the bytes are written again and the metadata fields the upload sends with a value replace the stored ones (a field sent empty reads as not sent and keeps its value; `PATCH /files` clears one). A revived file is `active` while documents still reference it (a force-delete keeps the count), `orphan` otherwise.

---

## What is NOT Bulk

These endpoints remain single-entity or have special semantics:

| Endpoint | Reason |
|----------|--------|
| `GET /entity/{id}` | Single-entity read |
| `GET /entities?page=...` | Paginated list |
| `POST /files` | Multipart file upload (inherently single) |
| `POST /templates/{id}/activate` | Cascading operation, not CRUD |
| `POST /templates/{id}/cascade` | Cascading operation |
| `POST /validate`, `POST /validate/bulk` | Read-like operations |
| `POST /terms/{id}/restore` | Single restore by ID |
| `POST /documents/query` | Complex query |
