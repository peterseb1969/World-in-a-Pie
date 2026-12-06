# Uniqueness & Identity

## Why This Matters

Consider three scenarios:

1. **Backup & restore:** You export namespace `production` and restore it to a test instance. Every terminology, term, template, and document must arrive with its original ID intact — or downstream references break.

2. **Multi-namespace operation:** You run `wip` and `partner-data` side by side. Both have a terminology called `COUNTRY`, but they're completely different entities. Uniqueness can't be global, or the second namespace can never be created.

3. **External system integration:** A vendor sends you records keyed by their internal ID (`SAP-PATIENT-4291`). You need to map that to your canonical WIP ID without losing the vendor's key.

WIP's uniqueness model is designed around these realities. It uses **namespace-scoped uniqueness** for domain entities, a **central Registry** as the single source of truth for IDs, and **synonyms** for linking alternative identities to the same canonical entry.

---

## The Three-Tier Model

### Tier 1: Global Uniqueness (Instance-Wide)

Only two things are globally unique across the entire WIP instance:

| What | Example | Why |
|------|---------|-----|
| Registry `entry_id` | `019469a0-cccc-7abc-...` (UUID7) | Cross-namespace lookup anchor |
| Namespace `prefix` | `wip`, `partner-data`, `backup-2026` | Isolation boundary identifier |

These must be globally unique because they serve as cross-cutting identifiers. The Registry's `entry_id` is the root of all identity — every terminology, term, template, document, and file ultimately traces back to one.

**An entity's id is its Registry `entry_id`**, so entity ids (`terminology_id`, `term_id`, `template_id`, `document_id`, `file_id`) are unique install-wide too: the Registry mints or accepts each one under a unique index, whatever the namespace's id algorithm (a prefixed sequence is counted per prefix, install-wide). Code may look an entity up by its id alone. Two entities under one id would be corruption, not a state the platform produces — which includes namespaces that shared a prefix under the older per-namespace counters. Across installs nothing is guaranteed; that is what composite keys are for.

### Tier 2: Namespace-Scoped Uniqueness

The stores' MongoDB indexes are scoped to the namespace; the install-wide uniqueness of the id itself comes from the Registry (Tier 1). The document id index is the one exception, below the table:

| Entity | Unique Key | MongoDB Index |
|--------|-----------|---------------|
| Terminology | `(namespace, terminology_id)` | `ns_terminology_id_unique_idx` |
| Terminology | `(namespace, value)` | `ns_value_unique_idx` |
| Term | `(namespace, term_id)` | `ns_term_id_unique_idx` |
| Template | `(namespace, template_id, version)` | `ns_template_id_version_unique_idx` |
| Template | `(namespace, value, version)` | `ns_value_version_unique_idx` |
| Document | `(document_id, version)` | `document_id_version_unique_idx` |
| File | `(namespace, file_id)` | `ns_file_id_unique_idx` |

This means a terminology `COUNTRY` in namespace `wip` and `COUNTRY` in namespace `backup` are **independent entities**. They have different ids (each its own Registry `entry_id`), different data, different lifecycles. The *value* is what is scoped to the namespace.

**Why the document row leads with the id and not the namespace.** What is scoped to a namespace is an entity's *value*; its id belongs to the Registry, so `document_id` is unique install-wide like every other entity id (Tier 1), and the store indexes it that way: one id cannot exist at one version in two namespaces. Reads and deletes resolve a document by its id alone, so an id held twice is not two documents — the caller's namespace stops deciding which row answers, and a hard delete can ask `deletion_mode` of whichever namespace the lookup happened to land in. Normal writes cannot produce that state (the Registry refuses a pinned id it already knows, whatever namespace), but an interrupted ID-preserving restore could: its document rows are written before the Registry entries whose global index does refuse. Restore and merge now refuse a colliding id before writing anything, and `POST /backup/namespaces/{namespace}/validate` reports `duplicate_document_id` for the residue an index cannot express — the same id in two namespaces at *different* versions.

### Tier 3: Parent-Scoped Uniqueness

Some entities are unique within their parent, not just their namespace:

| Entity | Unique Within | Key |
|--------|--------------|-----|
| Term value | Terminology + namespace | `(namespace, terminology_id, value)` |
| Template version | Template family + namespace | `(namespace, template_id, version)` |
| Document version | Document family, install-wide (the id carries no namespace: Tier 1) | `(document_id, version)` |

A term value like `"Draft"` can appear in both the `DOC_STATUS` and `PRIORITY` terminologies. A template like `PERSON` can have versions 1, 2, 3 — all with the same `template_id` but different field definitions.

---

## The Registry Ontology: Identities, Never States

> **The Registry registers identities — "which thing is this" — never states.
> Versions, of documents and templates alike, are coordinates on an entity
> (`(id, version)`), not Registry citizens.**

This is the deliberate design, confirmed on a green-field review (see
`docs/design/template-identity-unification.md` §3): a version is never
upserted (it is the *output* of an upsert), never resolved from an alternate
identifier, and has exactly one name. Registering versions would add a
Registry write to every document write for zero resolution capability.
Stable-ID-across-versions is therefore the **norm** for WIP's two versioned
entities — documents and templates both keep one canonical ID with integer
version coordinates, unique on `(namespace, <id>, version)`.

The normative vocabulary that goes with this:

| Term | Meaning |
|------|---------|
| **the template** / **the document** | The logical entity: canonical UUID, registered identity, carries the versions |
| **a version** | A coordinate `(id, version)` on an entity — addressable, but not an entity: no canonical ID, no synonyms |
| **identity** | The registered key that determines "which one is this" (`(namespace, value)` for templates; the identity-hash composite for documents) — always the key, never the entity itself |

A change to an entity's identity is a **fork** (a new entity), never a new
version — for documents that means identity-field values, for templates the
name and the `identity_fields` declaration.

## The Registry: Single Source of Truth

The Registry is a **standalone registrar**. WIP services are its primary consumer, but it can be used independently for any identity management need.

### How IDs Are Generated

```
 Service                          Registry
    │                                │
    │  "Register this entity"        │
    │  composite_key: {key: value}   │
    ├───────────────────────────────►│
    │                                │ 1. Hash composite key (SHA-256 of
    │                                │    JSON-serialized key-value pairs)
    │                                │ 2. Search: any entry with this hash?
    │                                │    ├─ YES: return existing entry_id
    │                                │    └─ NO:  generate new entry_id
    │   entry_id, is_new             │
    │◄───────────────────────────────┤
    │                                │
```

The caller learns two things: **what ID to use** and **whether it's new or existing**. This single mechanism drives all create-vs-update decisions across WIP.

### Composite Keys

A composite key is a **dictionary of key-value pairs** that uniquely identifies an entity. Both the keys and values matter — `{"email": "alice@example.com"}` is a different composite key from `{"user_email": "alice@example.com"}`.

The Registry hashes the composite key by serializing the full dictionary to JSON with sorted keys, then computing SHA-256:

```python
# Input: {"namespace": "wip", "identity_hash": "a1b2c3...", "template_id": "019eee01-..."}
# Sorted JSON: '{"identity_hash":"a1b2c3...","namespace":"wip","template_id":"019eee01-..."}'
# Output: SHA-256 of that JSON string
```

Each entity type uses a specific composite key structure:

| Entity | Composite Key | Upsert Behavior |
|--------|--------------|-----------------|
| Terminology | `{"namespace": "wip", "value": "GENDER"}` | Same value in same namespace → same ID |
| Term | `{"terminology_id": "GENDER", "value": "Male"}` | Same value in same terminology → same ID |
| Template | `{}` (empty) | Always generates a new ID |
| Document (with identity_fields) | `{"namespace": "wip", "identity_hash": "...", "template_id": "019eee01-..."}` | Same identity → same document_id, new version |
| Document (no identity_fields) | `{}` (empty) | Always generates a new document_id |
| File | `{}` (empty) | Always generates a new file_id |

**Empty composite key = always new.** This is intentional for entities where every creation should produce a fresh ID.

### Stable IDs Across Versions

For versioned entities (templates and documents), the entity_id is **stable** — it stays the same across all versions:

```
Template "PERSON":
  ┌─────────────────────────────────────┐
  │ template_id: 019eee01-aaa1-7abc-... │  ← same across all versions
  │ version: 1  │  version: 2           │
  │ fields: ... │  fields: ... (updated)│
  │ status: active │ status: active     │
  └─────────────────────────────────────┘
```

The **true unique key** is `(namespace, entity_id, version)`. Multiple versions can be active simultaneously — this enables gradual migration where some documents use v1 and others use v2.

---

## Identity Hash: Document Deduplication

Templates can declare `identity_fields` — the fields that determine whether two documents represent the same real-world entity. The identity hash is computed by the **Document-Store**, not the Registry. The Registry receives it as an opaque value inside the composite key.

### How the Two Hashes Relate

There are two hashes involved, computed by different services for different purposes:

```
Document-Store                              Registry
    │                                           │
    │  1. Compute identity_hash from            │
    │     identity field values                 │
    │     sha256('{"email":"alice@..."}')       │
    │     → "a1b2c3..."                         │
    │                                           │
    │  2. Build composite key dict:             │
    │     {"namespace": "wip",                  │
    │      "identity_hash": "a1b2c3...",        │
    │      "template_id": "019eee01-..."}            │
    │                                           │
    │  3. POST /entries/register ──────────────►│
    │                                           │ 4. Hash the entire dict
    │                                           │    (JSON → SHA-256)
    │                                           │    → composite_key_hash
    │                                           │ 5. Lookup by composite_key_hash
    │                                           │ 6. Return entry_id, is_new
    │◄──────────────────────────────────────────│
```

| Hash | Computed by | Algorithm | Stored on | Purpose |
|------|------------|-----------|-----------|---------|
| Identity hash | Document-Store | `sha256(canonical_json(identity_values))` | Document record (`identity_hash`) | Domain concept: "what real-world entity is this?" |
| Composite key hash | Registry | `sha256(json({"namespace":..., "identity_hash":..., "template_id":...}))` | Registry entry (`primary_composite_key_hash`) | Infrastructure concept: "have I seen this registration before?" |

The identity hash is an **input** to the composite key — one of the values in the dictionary. The Registry doesn't know or care that it's a hash; it treats it as an opaque string.

### Identity Hash Algorithm

```python
def compute_identity_hash(data, identity_fields):
    # Extract identity values into a dict keyed by field name (dot-notation
    # paths supported). Raises if any identity field is missing or null —
    # identity fields are mandatory, so a complete document always resolves.
    identity_values = {field: extract(data, field) for field in identity_fields}
    # Canonical JSON is the dedup contract: sorted keys, no whitespace,
    # ASCII-escaped, str() fallback for non-JSON types (datetime, UUID).
    canonical = json.dumps(
        identity_values,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
```

This is an **internal computation** — the digest is a dedup key stored on the document, never a request/response format. Both field names and values are included, because they are the JSON object's keys and values: `{"email": "alice@example.com"}` hashes differently from `{"user_email": "alice@example.com"}`.

**What feeds the hash — the resolved-referent rule.** A term- or reference-typed identity field contributes the canonical ID of what it resolves to (`term_id`, referenced `document_id`, …), never the submitted spelling — so every alias or synonym of one referent yields one identity, and a referent's rename does not fork documents. The rule is fail-closed: a referent identity field that cannot be resolved rejects the write instead of hashing the spelling. Plain fields (string, number, date, …) feed their submitted values as shown above. Full table and worked example: `docs/data-models.md` § Identity Hash Algorithm.

The same values form the document's identity-values synonym in the Registry, `{"@template": <template value>, <identity field>: <value>, …}`. A term or reference identity field holds its resolved ID there too, so a document whose identity references another document is not one more bearer of that document's name, and a bare reference to the name keeps resolving. Entries written before this rule hold the spelling; `POST /api/document-store/maintenance/rehash-identities` replaces it.

### Example

```
Template PERSON:
  identity_fields: ["email"]

Document 1: { "email": "alice@example.com", "name": "Alice" }
  → identity_hash: sha256('{"email":"alice@example.com"}') = "a1b2c3..."
  → composite key sent to Registry: {"namespace": "wip", "identity_hash": "a1b2c3...", "template_id": "019eee01-..."}
  → Registry: NEW → document_id: "019-uuid-001", version: 1

Document 2: { "email": "alice@example.com", "name": "Alice Smith" }
  → identity_hash: "a1b2c3..." (same — same email)
  → same composite key → Registry: EXISTING → document_id: "019-uuid-001", version: 2
  (Same person, updated name → new version, not new document)

Document 3: { "email": "bob@example.com", "name": "Bob" }
  → identity_hash: "d4e5f6..." (different email)
  → different composite key → Registry: NEW → document_id: "019-uuid-002", version: 1
```

Templates with **no identity_fields** use an empty composite key — every submission creates a brand new document. This is correct for event logs, audit entries, and other append-only data.

**Namespace scoping:** The identity hash covers only the field values. Uniqueness is per-namespace because the composite key includes `{"namespace": ...}`. Two documents in different namespaces can share the same identity hash but receive different `document_id`s.

### PATCH Cannot Change Identity

`PATCH /api/document-store/documents` creates a new version of an existing document by applying an RFC 7396 merge patch (see `docs/api-conventions.md`). It is **forbidden** to change any identity field or the namespace via PATCH:

- Attempting to patch a template-defined identity field fails with `error_code: "identity_field_change"`. A term or reference identity field is compared by the referent it resolves to, so another alias of the same term is not a change. That needs the stored version's own resolution of the field; a version written without one (namespace validation reports `identity_resolution_missing`) is compared by spelling, and any respelling is refused
- The new version **preserves** the original `identity_hash` — it is invariant under PATCH, never recomputed
- The new version **preserves** the original `template_version` — PATCH validates against the version recorded on the document, not the latest template version
- The namespace is not a patchable field — it is fixed at document creation

If you need a document with a different identity, use POST to create a new one. The identity hash is the document's domain identity — changing it would silently break every synonym, Registry entry, and downstream reference that points at the old hash. PATCH is for correcting non-identity data within a stable identity; POST is for "this is a different real-world entity."

---

## Registry Synonyms

A synonym is an **alternative composite key** (a different set of key-value pairs) that resolves to the same canonical entry. This is one of the Registry's most powerful features.

### What Synonyms Are

Every Registry entry has a **primary composite key** and zero or more **synonyms**. A lookup by any of these key-value dictionaries returns the same `entry_id`:

```
Registry Entry:
  entry_id: "019-uuid-42"
  primary_composite_key: {"namespace": "wip", "value": "PERSON"}
  synonyms:
    - composite_key: {"namespace": "backup", "value": "PERSON"}
    - composite_key: {"vendor": "SAP", "patient_type": "OUTPATIENT"}
```

A query for `{"namespace": "backup", "value": "PERSON"}` returns `019-uuid-42` — the same entry as the primary key. The synonym's key-value structure can be completely different from the primary key's structure.

### Use Case: Cross-Namespace Linking

When you know that entity X in namespace `partner` represents the same real-world thing as entity Y in namespace `wip`, you register X's composite key as a synonym of Y's entry:

```
POST /api/registry/synonyms/add
[
  {
    "target_id": "<canonical entry_id of Y>",
    "synonym_namespace": "partner",
    "synonym_entity_type": "documents",
    "synonym_composite_key": { "partner_patient_id": "P-8812" }
  }
]
```

Now a lookup for `{"partner_patient_id": "P-8812"}` resolves to the canonical WIP document.

### Use Case: ID Merging

Two canonical entries turn out to represent the same entity. You can **merge** them by making one a synonym of the other:

1. Choose which entry_id to keep as canonical (typically the newer or more complete one)
2. Merge via `POST /api/registry/synonyms/merge` with `preferred_id` and `deprecated_id`
3. The deprecated entry goes inactive and records `merged_into` = the preferred entry. Its keys move to the preferred entry with their claims: its ID (as the synonym `{"entry_id": <deprecated>}`), its primary key and its synonyms. The deprecated entry keeps a record of them, all inactive, and its primary key hash is cleared.

Resolving the deprecated ID (`/entries/resolve`, the path every service uses) now answers the preferred entry, through any chain of merges, so references already stored as the deprecated ID keep resolving. Re-registering the deprecated identity answers the preferred entry. A key a third entry holds refuses the merge, and nothing is merged. A merge is one-way: there is no unmerge.

### Use Case: Vendor ID Mapping

External systems have their own IDs. Register them as synonyms:

```
POST /api/registry/synonyms/add
[
  {
    "target_id": "<canonical entry_id>",
    "synonym_namespace": "wip",
    "synonym_entity_type": "documents",
    "synonym_composite_key": { "vendor": "SAP", "vendor_id": "MAT-4291" }
  }
]
```

When a client receives a vendor ID, it queries the Registry to resolve the canonical WIP ID. The client is responsible for this lookup — WIP doesn't automatically intercept vendor IDs in document data.

### How Synonym Resolution Works

```
 Client                               Registry
    │                                     │
    │  "Lookup by composite key"          │
    │  {"vendor": "SAP",                  │
    │   "vendor_id": "4291"}              │
    ├────────────────────────────────────►│
    │                                     │ 1. Hash the key-value dictionary
    │                                     │ 2. Search primary_composite_key_hash
    │                                     │ 3. Search synonyms.composite_key_hash
    │                                     │ 4. Return matching entry
    │   entry_id: "019-uuid-42"           │
    │◄────────────────────────────────────┤
    │                                     │
```

Both primary and synonym key hashes are indexed for O(1) lookup performance.

---

## Synonym Resolution at the API Boundary

While the synonym infrastructure (above) enables any composite key to resolve to a canonical entry, **universal synonym resolution** makes this transparent at every service API.

### How It Works

Every WIP service endpoint that accepts an entity ID resolves it at the API boundary, before business logic runs, through `wip-auth`'s door helper `resolve_or_404()`:

1. **Namespace context** comes from the `namespace` parameter, from a single-namespace API key, or from a qualified identifier's own prefix.
2. **With context**, every identifier — a canonical UUID included — is verified by the Registry (`POST /api/registry/entries/resolve`, through `resolve_entity_id()`): there is no format-based bypass. A miss answers 404; a value several entities hold is refused as ambiguous, never one of them picked; a Registry that does not answer is a 503, never a miss.
3. **Without context**, nothing is asked of the Registry: a UUID passes through unverified and, unless the door is `strict`, so does a value, for a door that has a by-value fallback of its own. A strict door (a filter with no fallback) answers 422 instead.

### Caching

Resolved synonyms are cached in-process for 30 seconds (`_CACHE_TTL`) to avoid repeated Registry calls; a resolve whose result will be written passes `bypass_cache=True`. The cache is keyed by `namespace:entity_type:raw_id`. Batch resolution (`resolve_entity_ids()`) resolves the uncached IDs, UUIDs included, in chunks of 200 per Registry call.

### Auto-Synonym Registration

When an entity is created, services automatically register a synonym composite key with the Registry:

```
Terminology "STATUS" created → synonym: {"ns": "wip", "type": "terminology", "value": "STATUS"}
Term "approved" in STATUS   → synonym: {"ns": "wip", "type": "term", "terminology": "STATUS", "value": "approved"}
Template "PATIENT" created  → synonym: {"ns": "wip", "type": "template", "value": "PATIENT"}
```

This registration is fire-and-forget — it runs asynchronously and failures don't block entity creation. The `wip-toolkit backfill-synonyms` command can register auto-synonyms for entities that existed before this feature was implemented.

### Practical Examples

```bash
# These are equivalent — both resolve to the same template
# (requires namespace context: either pass namespace explicitly,
# or use a single-namespace API key for automatic derivation)
POST /api/document-store/documents
{"template_id": "019abc12-def3-7abc-...", "data": {...}}

POST /api/document-store/documents
{"template_id": "PATIENT", "data": {...}}

# Term references are strict: the fully qualified 3-part form
# "wip:STATUS:approved" or a terminology-scoped opaque value resolve to
# the canonical term ID; the 2-part "STATUS:approved" shorthand is
# rejected (a value containing ':' is indistinguishable from it)
```

For the full design, see `docs/design/universal-synonym-resolution.md`.

---

## Cross-Namespace Behavior

### Design Decision: Values Per Namespace, Ids Install-Wide

What is scoped to a namespace is the *value*: `COUNTRY` in `production` and `COUNTRY` in `backup` are two terminologies, and the stores' indexes are `(namespace, …)`. The *id* is not: every entity id is a Registry `entry_id`, unique install-wide, so the same id never names entities in two namespaces of one install.

A copy of a namespace into another namespace on the same install therefore gets new ids: the backup design's `target_namespace` and `fresh` modes mint them and rewrite every internal reference (`docs/design/backup-restore-redesign.md`); the `restore` mode keeps the archived ids.

### What This Enables

- **Backup & restore** with preserved IDs (`restore` mode)
- **Copying a namespace** under another name on the same install, with new ids
- **Fresh import** with ID remapping — WIP-Toolkit generates new IDs and rewrites all internal references, optionally registering old-to-new mappings as synonyms

### What Is Globally Unique

The Registry `entry_id` — and with it every entity id — and the namespace `prefix`. These are the cross-cutting identifiers that must never collide on one install.

---

## Error Handling

When a uniqueness constraint is violated:

| Scenario | HTTP Response | Per-item status | Detail |
|----------|--------------|-----------------|--------|
| Duplicate composite key in Registry | `200` | `already_exists` | Returns existing entry_id — this is upsert, not an error |
| Duplicate `(namespace, value)` for terminology | `200` | `already_exists` | "Terminology 'X' already exists" |
| Duplicate `(namespace, term_id)` | `200` | `already_exists` | "Term ID 'X' already exists" |
| Duplicate `(namespace, terminology_id, value)` for term | `200` | `already_exists` | "Term value 'X' already exists" |
| Duplicate `(namespace, template_id, version)` | `200` | `error` | Prevented by service layer |
| Duplicate `(document_id, version)` — in one namespace or in two | `200` | `error` | Prevented by service layer; the store's install-wide unique index is the backstop, and an ID-preserving restore refuses a colliding id before it writes |

The entity write endpoints above return HTTP 200 with a BulkResponse. Duplicates are reported per-item via the `status` field — check each item's status rather than the HTTP status code. See `docs/api-conventions.md`.
