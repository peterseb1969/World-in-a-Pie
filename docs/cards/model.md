<!-- card-sources: what this card condenses; checked by components/mcp-server/tests/test_card_drift.py
wip://data-model sha256:7b5acc1a5eb43725 reviewed:04a387db
wip://conventions § Bulk-First: 200 OK Always sha256:214b0b733c5ad590 reviewed:3d947845
wip://conventions § Timeouts: a Timed-Out Write May Still Land sha256:38a8fce824029f07 reviewed:ad15744b
wip://conventions § Partial Updates: update_document (PATCH) sha256:7eca0220b79bc99d reviewed:ad15744b
wip://conventions § Idempotent Bootstrap (apps installing themselves) sha256:53e1985a967da38b reviewed:3d947845
wip://conventions § Soft Delete — Inactive Means Retired, Not Deleted sha256:be0be993b30c4ac4 reviewed:ad15744b
wip://conventions § Identity & Versioning sha256:fd5c96e342cd8e33 reviewed:ad15744b
wip://conventions § Namespaces & Authorization sha256:64f82a04606234e7 reviewed:846c745e
wip://conventions § Ontology Relations sha256:e0895717e79cd785 reviewed:ad15744b
wip://conventions § Template Cache sha256:f436476d4a4669f7 reviewed:ad15744b
wip://conventions § Deleting, Re-creating and Merging sha256:db228566fe9977b3 reviewed:ad15744b
docs/WIP_PoNIFs.md sha256:14f32c8a2c7bcf2a reviewed:3d947845
docs/design/ontology-support.md § What WIP Covers sha256:162d9dd66ec23c2d reviewed:ad15744b
docs/design/ontology-support.md § Model: TermRelation sha256:7bfb2187525e5f5a reviewed:ad15744b
docs/design/ontology-support.md § Relation Types sha256:bb495dedf5c7a143 reviewed:ad15744b
docs/design/ontology-support.md § Registry Synonyms for Identity Mapping sha256:3be476d75a963ddb reviewed:ad15744b
docs/design/ontology-support.md § Interaction with parent_term_id sha256:098d2ac7013dac3c reviewed:ad15744b
docs/design/ontology-support.md § Relation CRUD sha256:64f7f4d55afb7d9f reviewed:ad15744b
docs/design/ontology-support.md § Traversal Queries sha256:4f10faee9601502d reviewed:ad15744b
docs/design/ontology-support.md § Ontology Import sha256:706e77bac7913be9 reviewed:eb26b2df
docs/slash-commands/app-builder/wip-implement.md § Before Any MCP Calls sha256:5ce7611855169a2e reviewed:ad15744b
docs/slash-commands/app-builder/wip-implement.md § Steps — Strict Order, Using MCP Tools sha256:645952308210f554 reviewed:ad15744b
docs/slash-commands/app-builder/wip-implement.md § Error Handling sha256:105fdb4e38acc215 reviewed:ad15744b
docs/slash-commands/app-builder/wip-design-model.md § Steps sha256:0fcf6e4cf3aea868 reviewed:ad15744b
docs/slash-commands/app-builder/wip-design-model.md § Field Naming — Use WIP's Names sha256:6092590ffdb9293a reviewed:ad15744b
docs/slash-commands/app-builder/wip-design-model.md § Gate sha256:a47f066953868782 reviewed:ad15744b
-->
# WIP model card — Phase 2–3: designing and implementing the data model

## Gate — answer both out loud before any MCP write
- **Q1:** Is every terminology, term, template, field, identity field and edge type you are about to create or change part of the model the user approved? If not, STOP: that is a Phase-2 design event — go back, propose it, get explicit approval. Never add it inline.
- **Q2:** Are you about to persist app state (rules, config, per-doc-type behaviour, anything your code reads back) anywhere other than a `data` field of a declared template? If yes, STOP. Config is a document of a config template; a controlled vocabulary is a terminology. Unsure where it belongs → ask the user.
- Approval means the user explicitly said so ("approved", "go ahead", "looks good"). Questions or "let me think" are not approval.
- Before designing: `list_terminologies`, `list_terms`, `get_template_fields` — reuse what exists; never propose recreating it.

## Field naming — use WIP's names
- `mandatory: true` — NOT `required`.
- Identifiers are `value` (NOT `code`/`name`); display names are `label` (NOT `name`).
- Field types: string, number, integer, boolean, date, datetime, term, reference, file, array, object.
- `type: term` → `terminology_ref` (NOT `terminology_id`).
- `type: reference` → `reference_type` (document | term | terminology | template) plus `target_templates` (document refs) or `target_terminologies` (term refs).
- `type: object` → `template_ref` (NOT `template_id`) plus `template_ref_version` (mandatory with `template_ref`).
- `type: array` → `array_item_type` (unset: items unchecked); `array_terminology_ref` / `array_template_ref` / `array_file_config` for term / object / file items; an array of references must set `reference_type`.
- Terms: `value` (unique within terminology), `label`, optional `description`, `names` or `aliases`.
- `full_text_indexed: true` only on string fields with reporting sync enabled.
- Field names: no `.`, `"` or NUL.

## Identity fields — the hash decides create vs update
- `create_document` is an upsert: same identity hash → new version of the same document; different hash → new document.
- Identity fields are the natural key: the minimum fields that say "this is the same real-world thing".
- Never put timestamps, run ids or other per-run data in identity fields — every hash becomes unique and you get duplicates instead of versions.
- Avoid timestamps in non-identity fields too — they force a new version on every otherwise unchanged write.
- Too many identity fields → corrections create duplicates; too few → different entities collide. Both are silent.
- Empty `identity_fields` = append-only: every create makes a new document, and `update_document` (PATCH) is rejected with `append_only`. Use it only for event logs and similar.
- Do not add a synthetic identity field to a template that should be append-only.
- A term- or reference-typed identity field hashes the resolved referent's canonical ID, not the spelling: aliases of one term are one identity. If it cannot be resolved the write is rejected (fail-closed); an ambiguous name on an identity field is rejected too.
- `identity_fields` and their types are fixed (`identity_fields_immutable`); new identity = new template value. Get it right in Phase 2.
- PATCH cannot change identity fields (`identity_field_change`) — create a new document instead.

## `metadata.*` is never identity or structure
- `metadata.custom` is caller-attached context (source tags, loader hints, audit traces). It never feeds the identity hash.
- Never put `metadata.*` in `identity_fields` or `full_text_indexed` — rejected. Never branch, sort or dedup on it.
- If a value needs meaning, it is a `data` field on the template schema (a Phase-2 change).

## Creation order
- namespace (`create_namespace` / `upsert_namespace`) → terminologies → terms → (term relations) → templates, referenced before referencing → documents.
- Why: a template's references (terminology_ref, target_templates, …) are resolved when the template is created — an unresolvable one fails the create. Documents are validated against active terms and existing referenced documents at write time.
- Model in your app's namespace (named in CLAUDE.md). MCP tools run with an admin key that spans namespaces: pass `namespace=` on every call.

## Draft mode and activation
- Create templates with `status: "draft"` to skip reference validation — for circular dependencies or order-independent creation.
- `activate_template` validates and activates, cascading to referenced drafts. All-or-nothing: if any template in the chain fails, none activate. `dry_run=true` validates only.

## Template versions
- `create_template` upserts on (namespace, value): identical → `unchanged`; a reporting-config-only difference → `updated` in place, no new version; any other difference → `updated`, version N+1, diff in `details`. Read the status; only a draft onto an existing value errors.
- `usage`, `versioned`, `reporting.table_name` and edge endpoint lists never change (`immutable_property`).
- `reporting.sync_enabled` and `sync_strategy` are one value per template: setting them on one version sets every version. Turning sync off deletes the template's reporting rows.
- The old version STAYS ACTIVE. Retire it with `deactivate_template(template_id, version=N)` — `version` is required.
- Always pass `template_version` in `create_document`; without it WIP picks "latest active", which may be the wrong one.
- "Latest" resolution is cached for 5 s — after a template change, wait or pin the version.
- `update_template` `fields` replaces the whole list — include unchanged fields.
- Test a schema change against live documents with `validate_template_candidate` before minting versions.

## Edge types (relationships between documents)
- An edge type is a template with `usage: "relationship"`; use `create_edge_type`.
- It needs two `reference_type: document` fields named exactly `source_ref` and `target_ref`, plus non-empty template-level `source_templates` and `target_templates`.
- Do not set `target_templates` on `source_ref`/`target_ref` — it is derived from the template-level lists and discarded.
- Properties of the interaction itself (role, quantity) are further fields.
- An edge lives in its source's namespace (`cross_namespace_relationship` otherwise); its target may be in another namespace the reference gates allow. A soft-deleted endpoint only warns.
- `versioned: false` (any template with identity fields; typically edges) = updates overwrite in place, documents stay at version 1, no history. It requires non-empty `identity_fields`; declare them explicitly, e.g. `[source_ref, target_ref]` (`create_edge_type` fills it in; `create_template` does not). A third field (e.g. `role`) allows several edges per pair. PATCH: `if_match` = `revision`, not `version`.
- Choose `usage` and `versioned` deliberately.
- To let new templates take part, widen with `add_edge_type_endpoints` — never delete and recreate (strands existing edges). Endpoints cannot be removed.
- Query with `get_document_relationships` and `traverse_documents`; these work only on `usage: "relationship"` templates.

## Term relations (hierarchies)
- If a vocabulary has natural parent-child or part-whole structure (taxonomy, classification, org chart, geographic containment), model it with term relations, not a flat list.
- Create with `create_term_relations([{source_term_id, target_term_id, relation_type}])`, e.g. "Cat is_a Animal" (source = child).
- Seeded types: is_a, has_subtype, part_of, has_part, maps_to, mapped_from, related_to, finding_site, causative_agent, regulates, positively_regulates, negatively_regulates. More can be added to `_ONTOLOGY_RELATIONSHIP_TYPES`.
- Verify with `get_term_hierarchy(term_id, direction=...)` — direction: children, parents, ancestors, descendants; one `relation_type` per call (default is_a). `list_term_relations` shows all of a term's relations.
- Bulk-load whole ontologies with `import_terminology` (OBO Graph JSON).
- Relations = "related entities"; Registry synonyms = "the same entity". Do not use one for the other.

## Addressing terms and other entities
- A term identifier is exactly one of: the canonical UUID; `ns:terminology:value`; or the field form (a `terminology` parameter plus the raw value, never colon-parsed).
- The 2-part `TERMINOLOGY:VALUE` shorthand is rejected (422) on every term endpoint. Prefer the field form.
- Other entities: a bare value resolves in your OWN namespace; `NS:VALUE` is the only value form that crosses (write `"kb:KB_TOPIC"`); a UUID crosses freely. Referencing another namespace needs read on it (closed by default); a refusal reads as "not found".
- In documents submit the term's value or name; WIP stores both value and term_id. Inactive terms are rejected in new documents.

## Bulk results — 200 OK always
- Every bulk write (creating, updating or deleting entities) returns 200 even when items fail. Check each `results[i].status` (created, updated, unchanged, error, skipped).
- Other writes (template activate, file upload, jobs, namespaces, API keys) are single-entity and fail with an HTTP error status.
- Branch on `results[i].error_code`, not the message text.
- Single-item MCP tools unwrap the result; bulk tools (`create_documents_bulk`, `create_templates_bulk`, `create_terminologies_bulk`) return the full envelope.
- On any failed call in Phase 3: stop, report the exact error, decide model issue (back to Phase 2) or WIP issue, ask the user.

## When the card is not enough
- `docs/WIP_PoNIFs.md` — the non-intuitive behaviours in depth.
- `docs/design/ontology-support.md` — term relations, traversal, OBO import.
- `wip://data-model` — field types, reference types, terms, templates, documents.
- `wip://conventions` — bulk responses, PATCH, upserts, namespaces, addressing, caches.
