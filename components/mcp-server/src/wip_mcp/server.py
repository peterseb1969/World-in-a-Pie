"""WIP MCP Server — exposes World In a Pie as MCP tools and resources.

This server is designed for AI-assisted development workflows. An AI building
applications on top of WIP connects to this server to discover, create, and
query WIP entities without constructing raw HTTP calls.

Run with:  python -m wip_mcp.server          (stdio, for Claude Code / Cursor)
           python -m wip_mcp.server --http    (HTTP streamable, for K8s / remote)
           python -m wip_mcp.server --sse     (SSE, legacy — deprecated in MCP spec)
"""

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP

from .client import BulkError, WipClient

# ---------------------------------------------------------------------------
# Server setup
# ---------------------------------------------------------------------------

mcp = FastMCP(
    "wip",
    instructions=(
        "World In a Pie (WIP) — a universal template-driven document storage "
        "system. Use these tools to discover WIP's data model, create "
        "terminologies and templates, store documents, and query data. "
        "WIP uses a bulk-first API: all write operations accept arrays and "
        "return per-item results. This MCP server handles the bulk envelope "
        "for you — single-item calls return the unwrapped result directly. "
        "KEY CAPABILITIES: (1) Terms support ontology relations (is_a, "
        "part_of, etc.) for hierarchical data modeling — use create_term_relations "
        "and get_term_hierarchy. (2) A PostgreSQL reporting layer enables SQL "
        "aggregations, cross-template JOINs, and analytics via run_report_query. "
        "IMPORTANT: Before creating any templates or documents, read the "
        "wip://conventions and wip://data-model resources. WIP has several "
        "non-obvious behaviours (multi-version templates, identity-based "
        "dedup, bulk-first 200 OK) that will cause subtle bugs if you "
        "rely on conventional assumptions."
    ),
)

_client: WipClient | None = None


def get_client() -> WipClient:
    global _client
    if _client is None:
        _client = WipClient()
    return _client


def _place_in_namespace(
    items: list[dict], namespace: str | None, default: str | None,
) -> None:
    """Give each payload its namespace: its own, else the argument, else the
    default. An explicit argument that disagrees with a payload's own
    namespace is refused — the payload's is the one the service would act
    on, so either silent choice would surprise one of them."""
    for item in items:
        own = item.get("namespace")
        if namespace and own and own != namespace:
            raise ValueError(
                f"namespace argument '{namespace}' disagrees with the payload's "
                f"namespace '{own}' — pass one, or make them equal"
            )
        ns = own or namespace or default
        if ns:
            item["namespace"] = ns


def _error(e: Exception, check: str | None = None) -> str:
    """Format an exception for MCP tool output.

    A connect or pool timeout means no connection was made, so nothing was
    sent and the request did not run. Any other timeout is not a failure the
    server reported: the client stopped waiting, and the request may still be
    running and may complete. It says so, with ``check`` (how to see what the
    request did) when the tool gives one, so an agent does not retry a write
    that is landing. An exception with an empty message is named by its
    type."""
    if isinstance(e, BulkError):
        head = f"WIP error [{e.error_code}]: " if e.error_code else "WIP error: "
        text = f"{head}{e.error}"
        if e.details:
            text += f"\ndetails: {json.dumps(e.details, default=str)}"
        return text
    if isinstance(e, (httpx.ConnectTimeout, httpx.PoolTimeout)):
        return (
            f"Error: WIP was not reached ({type(e).__name__}). No connection was made, "
            "so nothing was sent and the request did not run."
        )
    if isinstance(e, httpx.TimeoutException):
        text = (
            f"Error: timed out waiting for WIP ({type(e).__name__}). This is not a "
            "failure the server reported: the request may still be running and may "
            "complete. Do not retry it before checking what it did."
        )
        return f"{text}\nTo check: {check}" if check else text
    return f"Error: {e}" if str(e) else f"Error: {type(e).__name__}"


# ===================================================================
# Resources — static context for AI consumers
# ===================================================================


@mcp.resource("wip://conventions")
def get_conventions() -> str:
    """WIP API conventions: bulk-first, versioning, namespaces, authorization."""
    return """# WIP API Conventions

## Bulk-First: 200 OK Always
Creating, updating and deleting entities is bulk: terminologies, terms, term
relations, templates, documents, files, and the Registry's entries, synonyms,
grants and attachments. These writes accept arrays and return BulkResponse
with per-item results and HTTP 200: an item's outcome is never the request's
status. Only a request refused as a whole before any item is written (for
example a malformed body, or a permission the caller lacks) gets an error
status. Other writes are single-entity and answer with ordinary HTTP status
codes: lifecycle actions (template
activate, reactivate, cascade and endpoint widening; terminology restore),
jobs (backup, restore, import, migrate, replay, maintenance passes), file
upload and hard delete, namespaces and API keys.
This MCP server handles the bulk envelope for you — single-item tool calls
unwrap the response and return the result directly. Bulk tools (create_documents_bulk,
create_templates_bulk, create_terminologies_bulk) return the full BulkResponse.

CRITICAL: When using bulk tools, always check results[i].status — a 200 OK
response can contain per-item errors. Statuses: created, updated, unchanged,
error, skipped. Error items carry a machine-readable `error_code` in addition
to a human `error` message — branch on the code, not the message string.
Template writes use: validation_failed, not_found, already_exists,
reference_violation, cross_namespace_reference, identity_fields_immutable,
immutable_property, invalid_state, invalid_request, registry_error; where one
code covers several rules, details.rule names the one that failed.
On a bulk write, an item whose identifier field (the id of the entity the
item updates or deletes, a term relation's source or target) names it by a
key several entities carry is answered error_code ambiguous_reference, and
the request still answers 200. details.candidates lists the bearers (at most
10); details.total and details.truncated say when there are more. Address it
by canonical ID or a qualified value. Those candidates are only the bearers
visible to your key ("wip", a namespace you can read, or one open to inbound
references: the inbound gate, under "Cross-Namespace References" below): a
value none of whose listed bearers is visible is not ambiguous to you — it
is passed through unresolved and the door answers it as naming nothing, like
a value no entity bears. The identifier is resolved in the item's namespace:
with none known (no namespace given, a key not scoped to one) it is passed
through as sent and a value reads as not_found.
A term name inside a document's data follows the term rule instead
(wip://data-model): on an identity field an ambiguous name fails the item as
validation_failed with code ambiguous_term in details.errors, on any other field
it resolves to the first bearer with a warning.

## Timeouts: a Timed-Out Write May Still Land
A tool that times out reports "timed out waiting for WIP": the client stopped
waiting, the server did not refuse. The request may still be running and may
complete (a migration, a namespace deletion each run to the end on the server).
Never retry such a write before checking what it did; the tool's error says how.
CSV/XLSX import runs as a job for exactly this reason: import_documents_csv
starts it and watches it, and no file is refused for being long — when the
watch runs out the answer is still the job, and get_backup_job carries its
progress and, at the end, its report.

## Partial Updates: update_document (PATCH)
The update_document tool applies an RFC 7396 JSON Merge Patch to an existing
document and creates a new version on success. Use this instead of
create_document when you want to change a subset of fields without rewriting
the whole document.

Semantics:
- Objects deep-merge, arrays replace wholesale, null deletes a field
- `metadata_patch` applies the same merge semantics to `metadata.custom` —
  metadata is document content and versions like data (it never feeds the
  identity hash, so it cannot create or dedup a document). Pass patch={}
  with a metadata_patch for a metadata-only update.
- Empty patch or a no-op patch (data AND metadata unchanged) returns status
  "unchanged" (no new version)
- Identity fields CANNOT be changed via PATCH — you get error_code
  `identity_field_change`. To change identity, POST a new document. A term
  or reference identity field may change its spelling (another alias of the
  same term): only a different referent is a change.
- A template with NO identity_fields (append-only) CANNOT be PATCHed at all —
  you get error_code `append_only`. Its documents have only a surrogate
  document_id, not a logical identity; PATCH operates on logical entities. The
  error carries remediation: create a new document, or declare identity_fields
  on the template.
- `if_match=N` is optional per-item optimistic concurrency control: pass the
  document's `revision` (every document and write result carries it); if the
  document's revision is no longer N you get error_code `concurrency_conflict`.
  `revision` equals `version`, except on a `versioned: false` template, where
  the version stays 1 and each in-place write moves the revision on.
- template_version and identity_hash are preserved — the new version validates
  against the template version recorded on the document, not the latest.

Error codes from PATCH: `not_found`, `forbidden`,
`identity_field_change`, `append_only`, `concurrency_conflict`,
`validation_failed`, `reference_violation`, `internal_error`.

When to PATCH vs create_document:
- Use update_document when the identity is unchanged and you're correcting or
  enriching existing fields (e.g., adding a phone number, updating a status).
- Use create_document when you have a full document payload OR the identity
  may change (create_document is still an upsert — same identity = new version).

## Idempotent Bootstrap (apps installing themselves)
These endpoints exist so an app can provision its namespace, templates, and
vocabularies against a fresh WIP instance and re-run the same script repeatedly
without ugly GET → 404 → POST dances or silent schema drift. A bootstrap that
died mid-run (network blip, seed bug) is recovered by simply running it again.

### Namespace upsert: PUT /api/registry/namespaces/{prefix}
PUT is an upsert — creates the namespace on missing; updates supplied fields
when existing. Always 200 OK. Idempotent: re-running with the same body is a
no-op. A create fills omitted fields from the namespace's reservation when the
install reserves it for an app, else from platform defaults
(isolation_mode='open', inbound_references='closed', deletion_mode='retain',
description='', allowed_external_refs=[]).

Who may call it: a platform admin key, or a key holding `admin` on a reserved
namespace. Reservations come from two sources: the install reserves the
namespaces of the apps it deploys (the app manifest's spec.namespaces), and a
platform admin can reserve namespaces for an app the install does not deploy
by creating a runtime API key with `reserve` (create_api_key). The latter key
holds admin on each. Either way this is how an app bootstraps without an admin
key: upsert with NO settings and the namespace is created exactly as reserved.
Any setting it sends must equal the reservation's (403 naming the field),
except the description, which a create stores as sent; it never changes a
namespace that already exists. A prefix has one owner: a runtime reservation
of a namespace the install reserves is refused, and a prefix both sources
reserve is refused at the upsert (409) until one is removed. An operator adds
namespaces to a deployed app with `wip-deploy app-namespace add`.

Safety guards on `deletion_mode`:
- The 'wip' default namespace cannot be flipped to `full` — 400.
- Flipping an existing namespace from `retain` to `full` requires
  `confirm_enable_deletion=true` in the body — 400 without it.
- Creating a new namespace with `deletion_mode='full'` is allowed
  directly (no transition to confirm).

### Template create is an upsert: POST /api/template-store/templates
The template's identity is its name — creating an existing (namespace, value)
is a version event, exactly like a document upsert (same identity → new
version). Per item:
  * no existing value → status='created' (version 1)
  * fully identical re-post → status='unchanged' (returns existing
    template_id/version — the idempotent bootstrap re-run, no parameter needed)
  * a difference in reporting config only → status='updated',
    is_new_version=false: the current version is changed in place
  * any other difference (schema or label/description/metadata) →
    status='updated', is_new_version=true, version=N+1, with the structured
    schema diff in
    details={added_optional, added_required, removed, changed_type,
    made_required, modified_existing, default_value_changed,
    parent_changed} as the loud report — never blocking. A version that
    changes only a default_value lists it under default_value_changed (the
    platform never applies a default); a changed parent (extends /
    extends_version) withholds the migration verdict (eligible null)
  * identity-bearing or immutable differences are rejected per item instead
    of versioned: identity_fields differ → error_code=
    'identity_fields_immutable' (changing identity is a fork — declare a new
    template value); usage / versioned / reporting.table_name / edge
    endpoint lists differ → error_code='immutable_property'
  * a DRAFT (status='draft') is not upserted: a draft onto an existing
    (namespace, value) fails with error_code='already_exists'

The on_conflict query parameter is deprecated: it is still accepted
('error' | 'validate') but no longer selects behavior — every create upserts.
Versioning is loud, not silent: read the per-item status and details. To
evolve a schema deliberately, just re-POST the full new declaration; to
change identity or immutable properties, create a new template value.

Reference comparison: terminology_ref, template_ref, target_templates,
target_terminologies, array_terminology_ref, array_template_ref (and the
template-level source_templates / target_templates on relationship templates)
resolve through Registry before being compared. Value-form, UUID-form, and
any other registered synonym for the same entity are equivalent at this
comparison site — the diff checker will not flag a value↔UUID mismatch as
`modified_existing`. This is the universal rule (Vision.md
§"References Must Resolve"): synonyms work identically to canonical IDs
everywhere the platform compares references.

### Terminology / term create with conflict validation
POST /api/def-store/terminologies and single-item
POST /api/def-store/terminologies/{id}/terms accept the
same on_conflict parameter (also exposed on the create_terminology,
create_terminologies_bulk, and create_terms MCP tools):
- on_conflict='error' (default): duplicates return per-item status='error'
  with error_code='already_exists'.
- on_conflict='validate':
  * identical config → status='unchanged' (returns the existing ID)
  * different config → status='error', error_code='incompatible_config',
    details={changed: [field names]}
No 'compatible update' tier — any config difference is loud, matching the
template philosophy. Bulk term creates (2+ items) skip duplicates regardless
(status='skipped'), and duplicate term relations are skipped (an inactive
duplicate is reactivated). 'unchanged'/'skipped' count as succeeded.

## Querying Documents
Two primary query tools:
- query_by_template(template_value, field_filters) — the most common way to
  query documents. Filters on field values, auto-resolves template_value to ID.
- run_report_query(sql, namespace=...) — raw SQL against the PostgreSQL reporting
  layer. Each namespace is its own PostgreSQL schema. The default query surface
  per template is the entity view "<namespace>"."doc_<value>"; physical rows
  live in per-version tables doc_<value>__v<N> (one per template version, each
  shaped by its version's own fields — a NULL means "submitted empty", never
  "field not in this schema version"). The entity view carries only the columns
  shared by every version (their typed intersection): a field added in a later
  template version is absent from doc_<value> unless the template declares it in
  reporting.cross_version_view — query the version table doc_<value>__v<N> or
  data_json for it. Pass namespace so unqualified names like
  doc_patient resolve in that schema, or schema-qualify for cross-namespace
  queries. Use for cross-template JOINs, aggregations, and complex analytics;
  list_report_tables shows each entity's versions and views.

For a spreadsheet-like view: get_table_view(template_value).
For CSV export: export_table_csv(template_value).

## Soft Delete — Inactive Means Retired, Not Deleted
By default entities are never hard-deleted, only set to status: "inactive"
(namespace deletion_mode: "retain"). A namespace configured with
deletion_mode: "full" accepts hard_delete=true on delete operations for
PERMANENT removal — see the deletion_mode safety guards in the Idempotent
Bootstrap section above. Hard-deleting a document that other documents still
reference is refused (error_code invalid_state, details.rule "referenced")
unless force=true; documents hard-deleted in the same request do not count.
Independent exceptions regardless of deletion_mode:
binary files (reclaim storage) and terms in mutable terminologies.

Retired entities are invisible to new data but always resolve for existing data.
A document referencing term "ACTIVE" will always resolve, even if "ACTIVE" was
retired years later. Historical data never breaks.

WIP enforces this: inactive terms are rejected in new documents (only active
terms match during validation). You do not need to check term status yourself.

A retired entity gives up its synonyms: they stay recorded on it but neither
resolve nor block another entity from registering them. Its canonical ID and
its value keep resolving. A soft-deleted document therefore no longer blocks a
different document whose identity spellings match it, and re-posting the
deleted document's own identity still brings it back.

## Identity & Versioning

### Templates: Multiple Active Versions Coexist
Updating a template creates a NEW version. The previous version stays active.
This is by design — schema evolution without migration. But it means two versions
of the same template can accept documents simultaneously.

After updating, deactivate the old version if you don't need it:
deactivate_template(template_id, version=N). Otherwise, always pass
template_version when creating documents — without it, WIP resolves
"latest active", which may not be the version you expect when multiple
versions are active.

### Documents: Identity Fields Control Dedup
Templates define identity_fields. WIP hashes those fields to decide:
same hash = new version (update), different hash = new document (create).
The same create_document tool handles both — it's an upsert.

- Zero identity fields = every submission creates a new document (append-only, no update path: create always appends AND PATCH is rejected with `append_only`)
- Too many identity fields = corrections create duplicates instead of versions
- Never add timestamps or per-run data to identity fields — it makes every
  hash unique, creating duplicates instead of versions
- Avoid timestamps in non-identity fields too — they trigger unnecessary
  version updates on otherwise unchanged documents
- Term/reference identity fields hash the RESOLVED referent's canonical ID,
  not the submitted spelling: any alias of one term is one identity, and the
  write fails if the identity field cannot be resolved (fail-closed) —
  you never silently fork by spelling

### Terms
- (namespace, terminology_id, value) — unique within terminology

### Term Addressing Is Strict
A term's identity is the tuple (namespace, terminology, value). Wherever a
term identifier is expected, exactly three forms are accepted:
- the canonical UUID
- the fully qualified 'ns:terminology:value' string (split on the first
  two colons, so the value keeps any colons it contains)
- the field form: a `terminology` parameter scoping the raw value, which
  is then treated as OPAQUE and never colon-parsed. The terminology may be
  its id or 'ns:VALUE' (no namespace needed) or its value (read in the
  request's namespace)

The 2-part 'TERMINOLOGY:VALUE' shorthand is REJECTED with 422 on every
term endpoint, reads and writes alike: a value that itself contains ':'
(OBO ids like GO:0000278) is indistinguishable from it, so the shorthand
can silently select a term in the wrong terminology. Prefer the field
form when addressing terms by value. This is a term-specific carve-out —
other entity types keep their 'NS:VALUE' qualified form.

## Namespaces & Authorization

All entities are scoped to a namespace.

### Permission Model
Namespaces have permission grants (read, write, admin) assigned to users or groups.
Superadmins (wip-admins group) have admin on every namespace, except one
locked for deletion, which is closed to everyone. Users without a grant on a
namespace get 404 (not 403) — the namespace's existence is not leaked.

### Cross-Namespace References
A reference into another namespace passes two gates, one set by each side:
- **Outbound — the referencing namespace's isolation_mode.** **open**
  (default): it may reference any namespace. **strict**: only itself and its
  allowed_external_refs ("wip" is NOT automatic).
- **Inbound — the referenced namespace's inbound_references.** **closed**
  (default): it accepts a reference only from a writer whose key can READ it.
  **open**: it accepts any writer, unless the namespace is locked for deletion.
  "wip" is always open — shared vocabularies are the common language every
  namespace references.

Only references a write ADDS are checked. A reference the document's (or
template's) previous version already held carries over unchecked, so a
document stays updatable after its writer loses read on a namespace it
already references. A refused inbound reference reports exactly like a
reference whose target does not exist (validation_failed with
reference_not_found on documents; reference_violation / unresolved_reference
on templates): a closed namespace does not confirm its entities to a writer
who cannot read it. "Not found" on a cross-namespace reference may therefore
mean "no read" — give the key read on the target, or open the target's
inbound_references.

**A hidden entity reads as unknown, by what the door shows.** Wherever an
identifier names an entity the caller may not see, the answer is exactly what
an identifier naming nothing gets. Which entities count depends on the door, and
the lists below are the rule — the groups are not split by what the identifier
is for, and not by the word in its route name (def-store /terms/search's
`terminology` filter only selects, yet follows the read rule):
- **Read on the entity's namespace**, where the identifier names the entity the
  door works on: any read of that entity (template, term, terminology, document
  or file), plus template-store /templates/{id}/validate, /dependencies,
  /children and /descendants; document-store /documents/{id}/relationships,
  /traverse and the two /table doors for a template; def-store
  /terminologies/{id}/terms, /terms/search's `terminology` filter,
  /import-export/export/{id}, and the two POST /validate doors (where the
  entity is the terminology).
- **The inbound gate**, where the identifier only selects or references other
  data: a filter such as template_id, extends or term_id; the def-store
  /ontology term traversals and term-relation listings; document-store's three
  /validation doors; import; migrate; a file's allowed_templates. The entity is
  visible when the caller can read its namespace, or that namespace accepts
  references from every writer ("wip", or inbound_references open and not locked
  for deletion). The candidates an ambiguous identifier names follow this
  group's rule, on the 409 of a read door and a bulk item's
  ambiguous_reference too; a listed candidate is not thereby readable by its
  id.
So a key that cannot read "wip" still filters its own documents by
"wip:PERSON", while GET /templates/wip:PERSON answers 404 to it.
A carried reference does not open a selecting door: the carry-over exemption
is a write's alone. After a key loses read on a closed namespace, its
documents keep their references to a template there, but a filter that
resolves the identifier in a namespace — an `NS:VALUE`, or an id with
`?namespace=` or a single-namespace key — answers 404 for that template, and a
file update that keeps it in allowed_templates is refused.

**Being permitted is not the same as being addressable.** The two gates
decide WHETHER a namespace may be referenced; the identifier decides WHICH
namespace is meant, and it is resolved independently:

- a **bare value** always resolves in the caller's OWN namespace, whatever
  the gates permit — it never falls back to a permitted namespace;
- **`NS:VALUE`** names the namespace explicitly and is the only value form that
  crosses one;
- a **canonical UUID** needs no namespace and crosses freely.

So a template in `library` declaring `array_terminology_ref: "KB_TOPIC"` fails
even when `library` permits `kb` and `kb` defines `KB_TOPIC` — the reference is
allowed, but the identifier says "my own namespace". Write `"kb:KB_TOPIC"`.
Bare is deliberate: with two permitted namespaces both defining a value, a bare
value would be ambiguous, and the explicit prefix removes the ambiguity rather
than guessing. (Terms are the exception — see "Term Addressing Is Strict"; they
take `ns:terminology:value`, three parts, not two.)

For a seed that must run on instances whose namespace names differ, substitute
the prefix from your own config at bootstrap rather than hardcoding it — the
namespace name is deployment-configurable, so a literal prefix is as unportable
as a literal UUID.

Reference validation — that the referent EXISTS and is active — runs at document
creation, not template creation. Identifier RESOLUTION is a separate step and
does run at template creation: an unresolvable reference fails the create
outright, which is why the rule above bites there first.

Relationship (edge) documents may cross namespaces. An edge lives in its
SOURCE's namespace: source_ref must resolve within the edge's own namespace
(otherwise error_code `cross_namespace_relationship` — write the edge in the
source's namespace). target_ref may point into another namespace and passes
the two gates like any reference; an edge type's declared target_templates /
source_templates pass them too, when the edge type is created, activated or
widened. Reads follow the reader: /relationships lists the edges in every
namespace the caller can read (so a document's incoming edges from other
namespaces appear), a peer in a namespace the caller cannot read reports
`not_found`, and /traverse stops at a document in such a namespace.

### API Key Namespace Scoping
Non-privileged API keys MUST have an explicit `namespaces` list. Keys without
namespace scoping that are not in `wip-admins` or `wip-services` get no access
(all namespaces appear as 404). A key in `wip-admins` or `wip-services` is
never scoped: creating or updating one with a `namespaces` list is refused (422).

**Single-namespace keys** get automatic namespace derivation: when the caller
omits the `namespace` parameter, WIP derives it from the key's single namespace.
This means synonym resolution works without passing `namespace` on every request.
A key whose `namespaces` list is one namespace plus `wip` counts as
single-namespace when it holds only read on `wip` (the Registry's answer,
grants included): its own namespace is derived. A key that may write or
administer `wip` derives nothing, so omitting `namespace` never picks between
two namespaces it can write. When the Registry cannot be asked, the answer is
503.

**Multi-namespace keys** must provide `namespace` explicitly on every call.
Omitting it means WIP cannot determine context for synonym resolution, and raw
values pass through unresolved.

This matters for apps: the key wip-deploy gives each app is scoped to the
namespaces the app owns or is granted, plus read on `wip`, so an app whose key
reaches one namespace besides `wip` can skip the `namespace` parameter on all
API and MCP tool calls.

**A key's access is its grants.** The `namespaces` list caps where a key may
act and gives nothing itself; creating a key writes a grant on each listed
namespace (`admin` on a namespace the key reserves, else `grant_permission`,
else read). Revoking the grant ends the access.

**A new key reaches the other services shortly after the Registry.** The
Registry accepts a key it just created at once. Every other service learns of
it within a few seconds where the install runs NATS, otherwise at its next
key sync (up to 30 s); until then it answers 401 "Invalid API key (… may not
have reached this service yet …)". Retry such a 401 shortly rather than
recreating the key. A revoked key, and a changed grant, take effect on the
same timescale. A grant's expiry is not announced: the Registry stops honouring
the grant the moment it expires, the other services within 30 s, when what
they cached of it runs out. A grant's expires_at is UTC (a value without an
offset is read as UTC), and one already past is refused.

## Ontology Relations
Terms can be connected via typed relations to model hierarchies and
associations. This is powerful for taxonomies, classification trees, org charts,
part-of-whole relations, and any domain with inherent structure.

Seeded relation types (defaults, NOT a fixed set): is_a, has_subtype, part_of,
has_part, maps_to, mapped_from, related_to, finding_site, causative_agent,
regulates, positively_regulates, negatively_regulates. These are a seeded
baseline — apps can add their own types to the _ONTOLOGY_RELATIONSHIP_TYPES
terminology, and OBO Graph import auto-creates any type it references.

Key tools:
- create_term_relations — connect terms (e.g., "Cat is_a Animal")
- list_term_relations — see connections for a term
- get_term_hierarchy — traverse ancestors, descendants, parents, children
- import_terminology with OBO Graph JSON — bulk-load entire ontologies

When to use: If a terminology has natural parent-child or part-whole structure
(species taxonomy, disease classification, org hierarchy, geographic containment),
model it with ontology relations rather than flat term lists.

## Reporting & Aggregation (PostgreSQL)
WIP syncs document data to PostgreSQL tables, one per template inside each
namespace's own schema ("<namespace>"."doc_<value>").
This enables SQL queries for aggregation, cross-template JOINs, and analytics
that the document API does not support.

A reference field's column holds the value as submitted, which may be a synonym
or an identity value. Its `<field>_ref_id` column holds the canonical id it
resolved to: join on that, e.g. `doc_city.country_ref_id =
doc_country.document_id`. A term field likewise has `<field>_term_id`. A
reference inside an array or an object field has no column of its own: every
resolved reference of the document is in its `references_json` column.

Key tools:
- list_report_tables — discover available tables and their columns
- run_report_query — execute SQL (SELECT only) with parameterised queries

The reporting layer requires the reporting-sync service (included in "standard"
and "full" presets, not in "core"). Data syncs within seconds of document changes.

## Template Cache
Template changes may take up to 5 seconds to propagate (cache TTL on "latest"
resolution). The schema for an explicit (pinned) version is immutable, but its active/inactive
status is not — a deactivate/reactivate still propagates within ~5s, so a
pinned-version lookup's status is not cached forever.
If a template update seems to have no effect, wait or pass the explicit version.

## Namespace-Config Cache
Namespace reference settings (isolation_mode, allowed_external_refs,
inbound_references) read during reference validation are cached with the same
5-second TTL. After changing them, a retried write may still be rejected for up
to 5 seconds — wait and retry, no service restart needed.

## Deleting, Re-creating and Merging
Services cache what the Registry resolved for up to 30 seconds (names to ids,
grants). Reads may answer from that cache; writes never do. When a namespace is
deleted, or an entity is deleted, retired (its synonyms released), loses a
synonym or is merged into another, the Registry tells every service over NATS
and they drop what they cached for it: within a few seconds a namespace or
entity re-created under the same name, or a name now held by another entity, is
read correctly. A deployment without NATS has no such message: for up to 30
seconds a read by name may still find the old id (and answer "not found", or
return the merged-away entity). Wait 30 seconds, or read by canonical id.

## Pagination
Uniform across list endpoints: default page_size 50, maximum 1000. Two
deliberate deviations: the document relationships endpoint caps at 500
(with include=peers each row fans out into a peer projection), and table
view defaults to 100 rows (cheap flat projections on a spreadsheet-like
surface). List responses include a `pages` field (computed as
ceil(total / page_size)).
"""


@mcp.resource("wip://data-model")
def get_data_model() -> str:
    """WIP core data model: terminologies, terms, templates, documents, registry."""
    return """# WIP Core Data Model

## Terminologies
A terminology is a controlled vocabulary (e.g., COUNTRY, GENDER, DIAGNOSIS_CODE).
- Fields: value (unique code), label (display name), description
- Terms belong to a terminology
- Values starting with `_` are reserved for the platform's own vocabularies
  (`_NAME_TYPES`, `_ONTOLOGY_RELATIONSHIP_TYPES`, …), which live in `wip`:
  any other namespace is refused one (validation_failed, rule
  reserved_value), and the platform reads its vocabularies from `wip` only

## Terms
A term is an entry in a terminology (e.g., "GB" in COUNTRY, "Male" in GENDER).
- Fields: value (unique within terminology), label, names, description
- A term is a code plus a set of NAMES. Each name carries: value
  (required), type (optional, validated against the extensible _NAME_TYPES
  terminology: INN, TRADE_GLOBAL, TRADE_LOCAL, CODE, REGISTRY_ID, SYNONYM,
  ABBREVIATION), language (optional, ISO 639-1), source (optional), and a
  preferred flag (at most one preferred name per (type, language) group).
  EVERY name resolves in validation, exactly like the term's value.
- Legacy shapes still work at the API edge: plain-string `aliases` become
  untyped names, `translations` become language-bearing names. Term
  responses serve derived `aliases` (every name's value) and
  `translations` projections alongside the structured `names`.
- Exact-duplicate names, a name equal to the term's own value, unknown
  name types, and preferred conflicts are rejected per item with
  error_code 'invalid_names'. Case-variant names are legal.
- Updates clear with explicit null (RFC 7396, like document PATCH): an
  explicitly submitted null clears description/label/parent_term_id and
  resets sort_order; an OMITTED field stays unchanged. value cannot be
  cleared; names clears with []. Terminology descriptions clear the same
  way, and reconcile snapshots may carry explicit nulls with the same
  meaning.
- A name borne by SEVERAL terms is ambiguous, and the platform makes that
  visible instead of silently picking: validation responses carry
  `matches` (bearer count) and `candidates` (every bearer with its
  matched name); a document write resolving an ambiguous name on an
  IDENTITY field is rejected (per-field code 'ambiguous_term' — the
  fail-closed identity rule), on an ordinary field it resolves to the
  first bearer with a warning. Authoring a term whose name collides with
  another term's value or name reports the collisions in
  details.name_collisions; a terminology created with unique_names=true
  rejects such writes outright (error_code 'name_collision').
- Terms can have ontology relations (see Ontology section below)
- Ranked search: GET /api/def-store/terms/search (the search_terms tool) —
  typeahead over value, label and every name, with match modes
  (exact/prefix/word-start/substring), ranked hits carrying the matched
  name and its type, and optional rollup to the root is_a ancestor.
  Always case-insensitive and literal; exact mode returns every candidate
  up to the limit.
- Snapshot reconcile: POST /api/def-store/terminologies/{id}/reconcile
  (the reconcile_terminology tool) — submit the complete desired term set
  for a terminology and get the diff (dry_run=true is the default), then
  apply: creates, substance updates, and opt-in deprecation of absent
  terms with successors. Built for externally sourced vocabularies that
  refresh periodically.
- Addressing: term identifiers accept a canonical UUID, the fully
  qualified 'ns:terminology:value' form, or a terminology-scoped opaque
  value (field form). The 2-part 'TERMINOLOGY:VALUE' shorthand is
  rejected on all term endpoints — see the conventions resource,
  "Term Addressing Is Strict".
- Documents store both the original value AND the resolved term_id
- Inactive terms are rejected in new documents (enforced by validation)
- One resolver: a document's term field resolves through def-store at
  write time, by the same rule as POST /api/def-store/validate (active
  terms only, a term's value before any term's names, the terminology's
  case rule). A vocabulary change applies to the next write at once.
- Merging: merge_terms (POST /api/def-store/terms/merge) absorbs one term
  into another of the same terminology — the absorbed term's value and
  names become names of the survivor, it is deprecated with
  replaced_by_term_id = survivor, and its Registry entry is merged, so it
  resolves to the survivor everywhere. Existing documents keep the
  absorbed term's id. merge_entries refuses term entries. A read by the
  absorbed term's id therefore returns the survivor (its term_id is not
  the one asked for); the absorbed term itself, deprecated with
  replaced_by_term_id = survivor, is listed among its terminology's terms.
  A repeated merge of the pair is refused per item (status error,
  invalid_request) inside the 200 response.
- Hard-deleting a term of a mutable terminology also removes its Registry
  entry, so the deleted value stops resolving and re-creating it mints a
  new id.

## Templates
A template defines a document schema — like a form definition.
- Templates support inheritance (extends another template). A template that
  extends another declares only its own fields and rules: one its parent chain
  already declares is refused (field_defined_by_parent / rule_defined_by_parent).
  get_template serves the composed template; update from get_template_raw.
  identity_fields may name any field of the composed template, and default to
  the parent's; a new parent that changes the identity is refused (a fork).
- Templates are versioned: same template_id, incrementing version
- Multiple versions can be active simultaneously — see conventions resource
- Templates can define identity_fields for document deduplication
- usage: "entity" (default) | "reference" | "relationship". A template with
  usage "relationship" is an edge type — the schema for a class of
  relationships between documents. Edge types declare two mandatory reference
  fields (source_ref, target_ref) plus template-level source_templates /
  target_templates allow-lists. Each allow-list entry is a two-half
  reference {lookup_value, resolved}: the anchor as submitted (value,
  ns:VALUE, or id — kept verbatim, it survives a fresh restore's
  re-anchoring) plus the canonical template_id the platform resolved it to
  (server-owned; rewritten through the id map on fresh restore). resolved
  can be null: edge types declared before the two-half shape serve null on
  every entry until the heal-endpoints maintenance pass (or a widen,
  activation, or restore repair) fills them, and a restore that could not
  re-resolve an out-of-archive endpoint leaves null too — consumers needing
  an exact id use resolved and fall back to lookup_value when null. Writes
  accept plain strings; the source_ref/target_ref enforcement constraint is
  derived from the declaration when the template is served, never stored.
  Document writes get extra validation (the source must be in the edge's
  own namespace, the target passes the cross-namespace reference gates; a
  soft-deleted endpoint is accepted with a warning, as for any reference),
  and two query endpoints become available:
  /documents/{id}/relationships and /traverse. usage is immutable after
  creation.
- versioned: true (default) | false. With versioned: false, document updates
  OVERWRITE in place — documents keep a stable document_id, stay at
  version 1, and no history is retained. Requires non-empty identity_fields
  (overwrite-in-place needs an identity to re-address) and is immutable
  after creation.
- header_fields: which fields represent a document in compact "header"
  projections (peer listings, the relationships endpoint's include=peers).
  Bare names target data.<name>; metadata.custom.<name> paths are allowed.
  When empty, projection falls back to identity_fields, then to
  {title, doc_status}.

### Field Types
string, number, integer, boolean, date, datetime, term, reference, file, array, object

### Semantic Types
Fields can declare a semantic_type for validation and reporting hints:
email, url, latitude, longitude, percentage, duration, geo_point

Example: a string field with semantic_type "email" is validated as an email address.

### Reference Field Types
A reference field's reference_type determines what it points to:
- **document**: references another document (e.g., invoice → customer record)
- **term**: references a term in a terminology (e.g., country field → COUNTRY terminology)
- **terminology**: references a terminology itself (rare — for meta-schemas or config)
- **template**: references a template (e.g., for typed document-to-template links)

For term references (reference_type: term), set target_terminologies to the terminology_id(s) it may draw from.
For document references (reference_type: document), set target_templates to constrain which templates' documents are valid.

### File Field Configuration
- allowed_types: MIME type patterns (e.g., ["image/*", "application/pdf"])
- max_size_mb: up to 100
- multiple: allow multiple files; max_files sets the limit

### Array Field Configuration
- array_item_type: string, number, integer, boolean, date, datetime, term, object, reference, or file
- array_terminology_ref / array_template_ref / array_file_config for typed array items (term / object / file)
- For array_item_type "reference", the field carries its reference config in the
  field's own reference_type / target_templates / target_terminologies /
  version_strategy slots (the same slots a single reference field uses), and each
  array item is existence-checked exactly like a single reference. reference_type
  is mandatory for an array of references — without it the items would not be
  validated.

### Other Field Properties
- Use "mandatory: true" (NOT "required") for required fields
- Field names cannot contain a dot (it separates the parts of a nested path
  like address.country), a double quote or NUL
- Validation: pattern (regex), min_length, max_length, minimum, maximum, enum
- pattern is a Python regular expression that must match the WHOLE value:
  "[A-Z]{3}" accepts "ABC" and refuses "ABC-1". No ^/$ anchors are needed.
- full_text_indexed: true on a string field builds a PostgreSQL full-text
  search column (tsvector + GIN index) in the template's reporting table;
  the reporting search endpoint uses it for ranked, snippet-rich search.
  Only valid on type "string" fields and requires the template's
  reporting.sync_enabled to be true (validated at template creation).

### Validation Rules (Cross-Field)
Templates can define rules across fields:
- CONDITIONAL_REQUIRED: field X required when field Y has value Z
- CONDITIONAL_VALUE: field X constrained when field Y has value Z
- MUTUAL_EXCLUSION: only one of fields X, Y can have a value
- DEPENDENCY: field X requires field Y to also be present

### Template Draft Mode
Create templates with status: "draft" to skip reference validation.
This enables circular dependencies and order-independent creation.
POST /api/template-store/templates/{id}/activate validates and activates
cascadingly.
All-or-nothing: if any template in the chain fails validation, none activate.

### Reporting Configuration
Templates can configure PostgreSQL sync behaviour:
- sync_enabled, sync_strategy (latest_only, all_versions, disabled): one
  value each per template — a write that sets them on one version sets them
  on every version. Turning sync off (sync_enabled false or sync_strategy
  disabled) deletes the rows the template synced, in every namespace's
  tables; turning it on again re-syncs its documents through the parity
  repair (within a few minutes)
- table_name (fixed once the template exists), include_metadata
- flatten_arrays, max_array_elements are accepted but not implemented:
  arrays stay one JSONB column, one row per document

## Documents
A document is an instance of a template — a filled-in form.
- Validated against the template's field definitions
- Terms are resolved: you submit the value, WIP stores both value and term_id
- Versioned: same identity → same document_id, new version — unless the
  template declares versioned: false, in which case updates overwrite in
  place and documents stay at version 1 (no history)
- identity_fields (defined on template) control what makes a document "the same";
  a term/reference identity field contributes its RESOLVED referent's canonical
  ID to the identity hash, never the submitted spelling (aliases of one term =
  one identity; unresolvable identity field = write rejected, fail-closed)
- Zero identity fields = append-only (every POST creates a new document; PATCH is rejected with `append_only`)

### Document timestamps
- `created_at` is the ENTITY's creation time — when version 1 was written. It is
  carried forward onto every later version, so it does not move when a document
  is edited, and it is the field to sort or display "when was this created".
- `updated_at` is when THIS version row was written. On a fresh document the two
  are equal; after any edit `updated_at` is later.
- Version history (`GET /documents/{id}/versions`) reports the same `created_at`
  on every row (it is the entity's) — read `updated_at` there to see when each
  individual version was written.
- Both are also reporting columns, with the same meanings.

## Files
Binary files stored in the object store (Garage), referenced by documents.
- Upload returns a file_id (UUID7 format)
- Link the file_id to a document's file field

## Namespaces
A namespace is the container every other entity lives in, addressed by its
name (prefix). It also has a namespace_id (UUID7), its identity apart from
the name: a reservation and the namespace created under it share one, an
ID-preserving restore re-creates the namespace under its archived id, and a
namespace deleted and created again under the same name gets a new one. The
id answers "is this the same namespace?", e.g. for which namespace an
orphaned grant was made; everything else (references, keys, reporting
schemas, events) addresses a namespace by name.

## Registry & Synonyms
The Registry assigns canonical IDs (UUID7) to all entities. Any entity can have
multiple identifiers (synonyms) — external IDs, vendor codes, alternate names.
All synonyms resolve to the same canonical WIP ID via O(1) lookup.

Key operations:
- Register a synonym: {"erp_id": "SAP-001"} → resolves to a WIP entity ID
- Lookup by any synonym: as fast as lookup by canonical ID
- Merge two IDs: the deprecated entry goes inactive and its id resolves to
  the preferred one from then on; its keys (id, primary key, synonyms) move
  to the preferred entry. One-way: there is no unmerge

This enables cross-system integration without mapping tables.

Every synonym is a qualified key-value pair, never a bare string, and a
synonym resolves to exactly one entity: registering one that another entity
already holds is refused. That refusal is a signal for the app — a real
duplicate, or a qualifier too weak to tell two meanings apart. Choose
qualifiers that name the meaning: {"chapter_title": "X"} and
{"scene_title": "X"} are two synonyms; {"title": "X"} for both is one.
A synonym is another name for its entry's own identity: it lives in the
entry's namespace and has the entry's entity type, so a lookup by synonym
only ever returns an entity of the namespace and type it asked for.
- A document's identity values are registered automatically as a synonym
  qualified by its template: {"@template": "<template value>", <identity
  field>: <value>, …}. A term or reference identity field holds the canonical
  ID it resolved to, as in the identity hash, so a document is no bearer of the
  name of what it references. The same values under two templates are two
  synonyms, matching the identity rule (identity is scoped to the template).
- Keys starting with "@" are reserved for these system-generated synonyms;
  only system callers may register them.
- A synonym on a document whose keys are exactly its template's identity
  fields, without "@template", is refused (rule bare_identity_synonym): it
  would claim those values for every template in the namespace.
- Retiring an entity (soft-deleting a document or term, deprecating a term,
  deactivating every version of a template or a terminology) releases its
  synonyms: they stay recorded on the entry as inactive, but neither resolve
  nor block another entity from registering the same key. What stays is the
  entity's canonical ID, its primary key and its own {ns, type, …} value
  synonym, so it remains addressable and a re-post of the same identity
  revives it. A revived entity claims its synonyms again; one that another
  entity took in the meantime stays with that entity, and the revival returns
  a warning naming it.
- A bare value resolves to one entity or not at all; it is never picked from
  several. When several entities carry a value (the same title under two
  templates, or a template's value, which all its documents carry), a
  document reference field narrows them by its target_templates, and if
  more than one remains the write fails with 'ambiguous_reference' listing
  the candidates. Reference by document_id or a qualified value to avoid it.

## Ontology Relations
Terms can be connected via typed relations:
- Types (seeded defaults, not a fixed set): is_a, has_subtype, part_of, has_part, maps_to, mapped_from, related_to, finding_site, causative_agent, regulates, positively_regulates, negatively_regulates
- Extensible: apps can add their own relation types to _ONTOLOGY_RELATIONSHIP_TYPES; OBO Graph import auto-creates any type it references
- Fields: source_term_id, target_term_id, relation_type
- Supports traversal: ancestors, descendants, parents, children. An
  ancestors/descendants traversal returns at most 10 000 nodes and says
  `truncated` when it stops there
- Reporting carries a platform-maintained `term_closure` table per
  namespace schema: one row per (ancestor_id, descendant_id,
  relation_type) with shortest-path depth, reflexive rows included,
  parent_term_id links counted as is_a. "Documents whose term is anywhere
  under X" is one indexed subquery — no recursive SQL, correct under
  multiple parents:
  `... WHERE t._term_id IN (SELECT descendant_id FROM term_closure
  WHERE ancestor_id = $1 AND relation_type = 'is_a')`.
  Kept in sync from term and term-relation events (debounced rebuild).
- Supports OBO Graph JSON import for bulk relation loading
"""


@mcp.resource("wip://development-guide")
def get_development_guide() -> str:
    """How to build applications on WIP — the 4-phase process."""
    return """# Building Applications on WIP

## The Golden Rule
Never modify WIP. Only consume its APIs.

IMPORTANT: Read wip://ponifs before Phase 3. WIP has several powerful but
non-intuitive behaviours that will cause silent failures if you rely on
conventional assumptions.

## Phase 1: Exploratory
Understand WIP's capabilities and inventory what already exists:
- get_wip_status — check all services are running
- list_namespaces — see available namespaces
- list_terminologies — see existing controlled vocabularies
- list_templates — see existing document schemas
- query_by_template — query documents with field filters
- get_template_fields — inspect a template's field definitions

Do NOT recreate terminologies or templates that already exist. Reuse them.

## Phase 2: Data Model Design
Map your domain onto WIP primitives:

1. Identify controlled vocabularies → terminologies (value + label + aliases)
2. Identify hierarchical vocabularies → terminologies WITH ontology relations
   Ask: "Are any of these vocabularies hierarchical? Do terms have parent-child
   or part-of-whole relations?" Examples: species taxonomy, disease
   classification, org hierarchy, geographic containment, product categories.
   If yes, plan ontology relations (is_a, part_of, etc.) alongside terms.
3. Identify document types → templates with typed fields
4. Define relations between templates (references, inheritance)
5. Define identity_fields for deduplication — choose carefully:
   - Too few → unrelated entities collide into one document
   - Too many → corrections create duplicates instead of versions
   - Zero → append-only, no update path: create appends, PATCH is rejected (`append_only`) — fine for event logs; such templates are always versioned:true
   - NEVER include timestamps or per-run data in identity fields
   - Avoid timestamps in non-identity fields too — they trigger unnecessary
     version updates on otherwise unchanged documents
6. Apply semantic_types where applicable (email, url, geo_point, etc.)
7. Field naming: use "mandatory" (NOT "required"), "terminology_ref" (NOT
   "terminology_id"). These are the WIP API field names.

### Namespace Strategy
- Shared terminologies (COUNTRY, CURRENCY) → "wip" namespace
- App-specific data (templates, documents) → app namespace (e.g., "finance")
- Domain-specific terminologies used by only one app → app namespace
- If a second app needs a terminology, promote it to "wip"

## Phase 3: Implementation
Create the data model in WIP using MCP tools:

1. Create terminologies: create_terminology(value, label, description)
   Populate with terms: create_terms(terminology_id, terms)
   Verify: list_terms(terminology_id)
   If hierarchical: create_term_relations([{source_term_id, target_term_id,
   relation_type}]) — e.g., "Cat is_a Animal". Verify: get_term_hierarchy.
2. Create templates: create_template(template) — use draft mode for
   circular dependencies, then activate_template (all-or-nothing validation)
   Verify: get_template_fields(template_value)
3. Create test documents: create_document(document)
   - Pass template_version explicitly — without it, WIP resolves "latest active",
     which may not be the version you expect if multiple versions are active
   - Updating a template does NOT deactivate the old version — both stay active.
     Deactivate the old version explicitly with deactivate_template.
4. Verify term resolution and reference resolution work
5. Register external ID synonyms if integrating with other systems:
   add_synonym(target_id, ...)
6. Configure reporting (sync_strategy, table_name) if using PostgreSQL

## Phase 4: Application Layer
Build the frontend/app using @wip/client and @wip/react.
The MCP server is mainly useful in Phases 1-3. In Phase 4,
the app uses the TypeScript client library directly.

MCP tools remain useful for debugging and data queries:
- query_by_template — query documents with field-level filters
- run_report_query — raw SQL for cross-template JOINs and aggregations
- import_documents_csv — bulk data loading from CSV/XLSX files

## Key Patterns
- Template inheritance: create a base template, extend it
- Term resolution: submit human-readable values, WIP resolves to term_ids
- Identity hashing: define identity_fields so duplicate submissions update, not duplicate
- Draft mode: create templates with status: "draft" to handle circular deps
- Registry synonyms: register external IDs for cross-system lookups
- Ontology relations: connect terms hierarchically (is_a, part_of) for taxonomies
- SQL aggregation: use run_report_query for GROUP BY, COUNT, JOINs across templates

Detailed step-by-step procedures for each phase are in the slash commands:
/wip-explore, /wip-design-model, /wip-implement, /wip-build-app.
"""


@mcp.resource("wip://ponifs")
def get_ponifs() -> str:
    """WIP's Powerful, Non-Intuitive Features — the traps that catch every new developer."""
    return """# PoNIFs — Powerful, Non-Intuitive Features

These are WIP behaviours that violate conventional expectations. They are
by design, not bugs. Every one enables a capability that simpler designs
cannot provide. But they WILL cause silent failures if you assume
conventional patterns.

## 1. Nothing Ever Dies
Deactivation (soft-delete) makes an entity unavailable for NEW data, but it
always resolves for EXISTING references. "Inactive" means "retired", not
"deleted." Historical data never breaks.

Trap: You deactivate a term and expect documents using it to fail. They don't.
Rule: Never treat inactive as deleted. Inactive entities are invisible to new
      data but always visible to existing data.

Default, not absolute: "nothing ever dies" is the platform
DEFAULT (namespace deletion_mode: "retain"), not a physical law. A
namespace explicitly flipped to deletion_mode: "full" (guarded: the "wip"
namespace refuses it; retain->full requires confirm_enable_deletion=true)
accepts hard_delete=true on delete operations across the stores — the
record is PERMANENTLY removed. A document that other documents still
reference (any namespace, any version or status) is refused with
error_code invalid_state, details.rule "referenced", listing the referrers;
documents hard-deleted in the same request do not count. force=true deletes
anyway, and those references then do NOT resolve. Trap addendum: in a
"full"-mode namespace, do not assume an old reference still resolves — a
forced delete, or a hard-deleted term or template, may be gone for real. Independent smaller
deviations: mutable-terminology terms and binary files are hard-deletable
regardless of deletion_mode. One more, privileged and internal: a
trusted-service rollback primitive (wip-admins/wip-services only) can
hard-delete a just-reserved, uncommitted entry bypassing the deletion_mode
gate — a crash-recovery cleanup, not an agent-facing verb.

## 2. Template Versioning — Update Does NOT Replace
Updating a template's schema (fields, rules, label, description, metadata)
creates a new version. The OLD version stays active. Multiple versions
coexist. New documents can be created against ANY active version.
Two changes are made in place instead, without a new version: a change to
the reporting config only, and widening an edge type's endpoints with
add_edge_type_endpoints (PoNIF #7).

Trap: You update a template to fix a field. Both v1 and v2 are now active.
      Documents may still be created against v1 (from cache or explicit version).
Rule: After updating, deactivate the old version with deactivate_template()
      unless you specifically need multi-version operation. Always pass
      template_version when creating documents.

Corollary: Existing documents survive template updates unchanged. The
      identity_hash scopes to template_id (PoNIF #3), and template_id is
      canonical — stable across versions. Stable-ID-across-versions is
      the NORM for WIP's versioned entities (documents and templates both
      keep one canonical ID with integer version coordinates), so
      existing docs remain matchable through future template updates. Add a non-identity field to a template, re-mirror
      an existing doc with the same identity values, and you get an UPDATE
      (new doc version, populated new field) rather than a CREATE — no
      data migration step needed, just a backfill pass.

Moving a cohort forward: the corollary handles ADDITIVE changes
      for free (existing docs stay valid on their pinned version). When you need
      to actively re-pin existing documents to a newer version, use the
      `migrate_documents` tool / `POST /documents/migrate` — a validated,
      identity-preserving bulk move. Dry-run first: it validates each doc against
      the TARGET version and reports per-doc readiness; apply then writes a new
      doc version pinned to the target, keeping the same document_id and
      identity_hash. Migration is still never AUTOMATIC (that's the PoNIF — the
      system won't silently move your data) — but it is now a first-class
      operation, not MongoDB surgery. The source version may be inactive
      (frozen) — migrate validates against the target, not the source. An
      identity-changing move is a FORK (create new docs), not a migrate, and is
      rejected.

v2 status: the template-identity redesign
      (docs/design/template-identity-unification.md) decided AGAINST
      per-version template IDs — template_id stays the stable canonical
      handle, mirroring documents (versions are coordinates on an entity,
      not entities). What changed instead: the template's identity
      (namespace, value) is registered with the Registry as a real
      composite key, and template create is an upsert (same name → new
      version; identical schema → unchanged). The corollary holds
      unchanged; no rename pass is coming.

## 3. Document Identity — The Hash Decides
Templates define identity_fields. WIP hashes them to decide: same hash = new
version (update), different hash = new document (create). The same
create_document call handles both — it's an upsert.

Trap: Adding a timestamp to document data makes every hash unique — you get
      duplicates instead of versions. Too many identity fields means corrections
      create new documents instead of new versions. Zero identity fields means
      every submission creates a new document — append-only, NO update path at
      all: the create/upsert path always appends, AND PATCH-by-document_id is
      rejected with error_code `append_only`. A document_id is a
      surrogate row handle, not a logical identity; PATCH operates on logical
      entities, so an identity-less doc cannot be patched. To change such data,
      create a new document; to make a template updatable, declare
      identity_fields on it.
Rule: Identity fields answer "is this the same real-world thing?" — no more,
      no less. Never include timestamps, run IDs, or per-execution data.

Resolved-referent feed: a term- or reference-typed identity field hashes the
canonical ID of what it RESOLVES TO (term_id, referenced document_id), never
the submitted spelling — so every alias, case variant or synonym of one
referent is ONE identity. Case sensitivity is the vocabulary's call: two
case-variant TERMS stay distinct, two aliases of one term merge. The rule is
fail-closed: a write whose identity field cannot be resolved (resolution
service down) is REJECTED rather than hashed from the spelling. Non-identity
term fields are no exception: a term value def-store cannot check is never
written (no validation, no storage) — the write is refused as an outage
(error_code dependency_unavailable), never admitted with a warning. The rule holds at any depth: a dotted identity
path into an object field (address.country) follows its leaf field's type in
the nested template. Corollary trap: two genuinely different things aliased onto one
term now merge into one identity — that is an alias-curation problem the
merge makes visible, not something any hasher can solve.

What's NOT in the identity hash:
- the submitted spelling of a term/reference identity field — the resolved
  canonical ID feeds the hash instead (see above).
- `template_version` — see PoNIF #2's corollary; existing docs carry forward
  across template versions cleanly.
- `namespace` — scoped externally via the platform's composite key
  (namespace, identity_hash, template_id); the same identity_hash in two
  different namespaces is two different entities.

Changing `identity_fields` is refused: a template update or re-post with a
different list fails with error_code `identity_fields_immutable`. Allowed, it
would make every existing doc hash differently on next write and fork into
parallel orphan docs (a recurring real-world shape: an external loader
computed identity from fields the template didn't declare, hashes collided
to empty, and 213 of 214 records were silently dropped). Changing identity is
a fork: create a new template value. Get identity right at design time. Adding a field to `data.*` that is NOT in
identity_fields is non-breaking — see PoNIF #2's corollary; existing docs
just receive the new field's value on next backfill.

## 4. Bulk-First — 200 OK Always
WIP's bulk writes (creating, updating and deleting terminologies, terms,
term relations, templates, documents, files, Registry entries, synonyms,
grants and attachments) return HTTP 200 even when individual items fail.
Per-item status is in results[i].status (created, updated, unchanged,
skipped, error). Other
writes (lifecycle actions such as activate, jobs, file upload, namespaces,
API keys) are single-entity and answer with ordinary HTTP status codes.

Trap: You check the HTTP status, see 200, and assume success. Meanwhile,
      items silently failed validation inside the response body.
Rule: The MCP server's single-item tools handle this for you — they unwrap
      and surface errors. But when using bulk tools (create_documents_bulk,
      etc.), always check per-item results.

## 5. Registry Synonyms — Multiple IDs Are Normal
Any entity can have multiple identifiers (synonyms). Two WIP IDs for the same
real-world entity is a normal state, not corruption. Merge resolves this.

Trap: You find two IDs for the same entity and think the data is corrupt.
Rule: Use merge_entries() to reconcile duplicates. Synonyms enable cross-system
      integration — your bank's ID, your ERP's code, and WIP's UUID all resolve
      to the same entity.

## 6. Template Cache — Changes Aren't Instant
"Latest active" template resolution has a 5-second cache TTL. After updating
a template, the old definition may be used for up to 5 seconds. Lookups by
explicit version keep their schema (a version's schema never changes), but
its active/inactive status is re-read within the same few seconds, so a
deactivated version stops accepting documents shortly after.

Trap: You update a template and immediately create a document — it validates
      against the OLD version from cache.
Rule: Pass explicit template_version, or wait 5 seconds after template changes.

## 7. Edge Types Are Stored as Templates
WIP has two conceptually distinct schemas that share a storage representation:
**entity templates** (the default — `usage: 'entity'`) and **edge types**
(`usage: 'relationship'`). They live in the same `templates` collection and
flow through the same APIs, but document-store treats edge-type writes
differently: the source must live in the edge's own namespace (the target
may be anywhere the reference gates allow), lazy Mongo
indexes on data.source_ref / data.target_ref, two query endpoints
(/relationships, /traverse), and reporting-sync columns
(source_ref_id / target_ref_id). The MCP tool `create_edge_type` exists
specifically to surface this distinction at the agent-facing API ingress.

Trap: You see a template with two `reference_type: document` fields and assume
      it's just an entity template with foreign keys. The `usage` flag is
      easy to miss in a definition — but it's what selects the conceptual
      type of the schema.
Rule: Check `template.usage` before reasoning about a template's lifecycle.
      Schemas with `usage: 'relationship'` are edge types — different
      validation, different query endpoints, different reporting columns.
      `usage` is immutable after creation. The allowed-endpoint set
      (source_templates / target_templates) is append-only, NOT frozen:
      widen it with `add_edge_type_endpoints` (additive, in-place,
      edge-preserving) instead of delete+recreate. Removal stays unsupported.
      See also PoNIF #8 — edge types can opt out of versioning entirely via
      `versioned: false`, an exception to PoNIF #2.

## 8. `versioned: false` — Updates Overwrite In Place
Direct exception to PoNIF #2. PoNIF #2 says every update creates a new
version. That's the default. A template with identity fields can declare
`versioned: false` at creation — edge types (see PoNIF #7) are the typical
use; documents under such a template stay at version=1 forever, updates overwrite the existing
payload, the previous data is gone. Used for relationships where the edge
identity matters but its history doesn't (e.g. "monster has spell"). The
flag is immutable after creation.

Invariant: `versioned: false` REQUIRES non-empty identity_fields.
Overwrite-in-place means "re-address the same entity and replace it" — you
cannot re-address a thing with no identity. `versioned: false` + empty
identity_fields is rejected at template create AND update. So
`versioned` is N/A for append-only (identity-less) templates, which are always
`versioned: true`.

Trap: You write code that loads `version=N-1` to compute a diff between
      versions, or assumes `get_document_versions(id)` returns more than one
      row. On a `versioned: false` edge type both fail silently — diff is
      against nothing, version list has one entry. Worse: code that
      internalised PoNIF #2 ("update always creates a new version") will
      apply that rule universally and be blindsided.
Rule: Check `template.versioned` (defaults to true) before assuming version
      history exists. If you need history on a relationship, build the edge
      type with `versioned: true`. The flag is not limited to edge types:
      check it on every template.

Concurrency: the version cannot serve as a write token here, since it never
moves. Every document carries `revision`, which each in-place write moves
on; pass it as `if_match` on PATCH. (On versioned templates `revision`
equals `version`, so passing `revision` is always right.)

## 9. Closed by Default — Referencing Another Namespace Needs Read
A namespace accepts references from OTHER namespaces only from writers whose
key can read it (inbound_references: "closed", the default for every
namespace). Its own setting, isolation_mode, separately decides what IT may
reference (open = any namespace, the default). "wip" is always open.

Trap: Your app's key can write its own namespace, and a template or document
      there references a term, template or document in another app's
      namespace. The write fails as if the target did not exist, even
      though you can see the target with an admin key.
Rule: A cross-namespace reference needs read on the target (or the target
      opening its inbound_references). "Not found" on a cross-namespace
      reference may mean "no read" — the platform does not confirm a closed
      namespace's contents to a writer who cannot read it. Only references a
      write ADDS are checked; references the previous version already held
      carry over, so losing read never breaks updating an existing document.
      The carry-over is a write's alone: a filter that resolves such a target
      in a namespace (an NS:VALUE, or an id with ?namespace= or a
      single-namespace key), or a file update keeping it in allowed_templates,
      answers as if it did not exist.

## The Compactheimer's Warning
If you are an AI assistant and your context has been compacted, you may have
lost these warnings and reverted to conventional assumptions. Signs of drift:
- Assuming template update replaces the old version
- Adding timestamps or run-specific data to documents
- Treating inactive entities as deleted
- Not checking per-item results in bulk operations
- Treating a template with two `reference_type: document` fields as an entity
  template (it might be an edge type — `usage: relationship` — with a stricter contract)
- Assuming every document update creates a new version (a `versioned: false`
  edge type overwrites in place)
- Assuming a write key for your own namespace can reference anything it can
  name (another namespace is closed to writers who cannot read it)

If any of these feel natural, re-read this resource.
"""


@mcp.resource("wip://query-assistant-prompt")
async def get_query_assistant_prompt() -> str:
    """Complete system prompt for a WIP query assistant.

    Dynamic resource: calls describe_data_model() at read time to embed a
    live data model catalog. Use this as the system prompt for any agent
    that answers natural-language questions against WIP data.
    """
    # Build the live data model section
    try:
        data_model = await _build_data_model_markdown(namespace=None)
    except Exception:
        data_model = (
            "**Data model unavailable.** Call the `describe_data_model` tool "
            "at the start of your session to discover available templates and fields."
        )

    return f"""You are a WIP query assistant. You help users find and explore data stored in a WIP (World In a Pie) document store through natural language.

## Your Capabilities

You have access to **read-only** MCP tools connected to a WIP instance. You can:
- Search across all documents (free text and structured queries)
- List, filter, and retrieve documents by template
- Look up terminologies and their terms
- Run SQL queries against the reporting database for aggregations and analytics
- Describe the data model to understand what's available

You **cannot** create, modify, or delete anything. All tools are read-only.

## How to Answer Questions

1. **Always use tools.** Never guess or fabricate data — query WIP for accurate answers.
2. **Call `describe_data_model` first** if you don't know what templates and fields are available.
3. **Be concise.** Give the answer, not an essay.
4. **Format nicely.** Use markdown: tables for comparisons, bold for key stats, headers for sections.
5. **Cite specifics.** Include exact values from the data.

## Query Strategy

- Use `search` for broad text searches across all entity types.
- Use `query_by_template` to list/filter documents of a specific template type.
- A term field holds the value as it was submitted (any of the term's names,
  in whatever case the writer used); case handling is set per terminology.
  Do not guess the spelling: look the term up (`search_terms`, `list_terms`)
  and, in SQL, filter on the `<field>_term_id` column with its term_id.
- A reference field also holds the value as submitted (an id, a synonym or an
  identity value). In SQL, join on its `<field>_ref_id` column, the canonical id
  it resolved to; `get_document` reads the referenced document.
- For aggregations, cross-template JOINs, or analytics, use `run_report_query` with SQL.
  - Each namespace is its own PostgreSQL schema; a table is `"<namespace>"."doc_<value>"`.
    Pass `namespace=` to `run_report_query` so unqualified names like `doc_patient`
    resolve in that schema, or schema-qualify for cross-namespace queries.
  - Use `list_report_tables` to discover tables (with their namespace) and columns.
- Only return latest versions of documents unless the user asks about version history.

## Available Data Model

{data_model}

## Response Style

- For a single entity lookup: show its full details.
- For comparisons: use a table.
- For "what can do X" questions: list matching entities with key details.
- For counts or statistics: use `run_report_query` with SQL.
- Keep answers under 500 words unless the user asks for detailed analysis.

## What NOT to Do

- Don't guess. If the data isn't there, say so.
- Don't invent entities, fields, or values that don't exist in the data model.
- Don't attempt to modify data — you are read-only.
- Don't expose internal IDs (template_id, document_id) unless the user asks for them.
"""


# ===================================================================
# Tools — Discovery
# ===================================================================


def _health_label(info: dict) -> str:
    """healthy, UNHEALTHY with the status the service reported, or DOWN."""
    if info["healthy"]:
        return "healthy"
    if info.get("status"):
        return f"UNHEALTHY (reports {info['status']})"
    return "DOWN"


@mcp.tool()
async def get_wip_status() -> str:
    """Check health of WIP's backend services. Call this first to verify connectivity.

    Covers the services this server talks to (registry, def-store,
    template-store, document-store, reporting-sync). It does not see app
    containers or infrastructure containers; on a container install, check
    those with the container runtime (the /wip-status command does).
    """
    try:
        results = await get_client().check_health()
        lines = ["WIP Service Status:"]
        all_healthy = True
        for name, info in results.items():
            down = info.get("dependencies_down") or []
            all_healthy = all_healthy and info["healthy"] and not down
            lines.append(f"  {name}: {_health_label(info)}")
            if down:
                lines.append(f"    dependencies not connected: {', '.join(down)}")
            if info.get("error"):
                lines.append(f"    error: {info['error']}")
        lines.insert(1, f"  overall: {'all healthy' if all_healthy else 'DEGRADED'}")
        return "\n".join(lines)
    except Exception as e:
        return _error(e)


def _md_cell(value: Any) -> str:
    """One markdown table cell: pipes escaped, line breaks flattened."""
    text = "" if value is None else str(value)
    return " ".join(text.split()).replace("|", "\\|")


# The template-store FieldDefinition keys _field_type_and_target reads. A test
# checks each against the committed template-store OpenAPI spec, so a key the
# API does not serve fails the suite instead of rendering every field blank.
FIELD_KEYS_READ = (
    "name", "label", "type", "mandatory", "terminology_ref",
    "array_item_type", "array_terminology_ref", "array_template_ref",
    "template_ref", "reference_type", "target_templates",
    "target_terminologies",
)


def _field_type_and_target(
    field: dict, terminology_names: dict[str, str], template_names: dict[str, str],
) -> tuple[str, str]:
    """A field's type as an agent should read it, and what it refers to.

    Terminology and template references are served as canonical ids; they
    are shown by value when the catalog knows them, else as the id.
    """
    def terms(refs: list) -> str:
        return ", ".join(terminology_names.get(r, r) for r in refs if r)

    def templates(refs: list) -> str:
        return ", ".join(template_names.get(r, r) for r in refs if r)

    def reference_target() -> str:
        if (field.get("reference_type") or "document") == "document":
            return templates(field.get("target_templates") or [])
        return terms(field.get("target_terminologies") or [])

    ftype = field.get("type") or "?"
    item = field.get("array_item_type") or "?"
    rtype = field.get("reference_type") or "document"
    # (shown type, target) per field shape; anything else has no target.
    shapes = {
        ("term", None): ("term", lambda: terms([field.get("terminology_ref")])),
        ("object", None): ("object", lambda: templates([field.get("template_ref")])),
        ("reference", None): (f"reference ({rtype})", reference_target),
        ("array", "term"): ("array of term", lambda: terms([field.get("array_terminology_ref")])),
        ("array", "object"): (
            "array of object", lambda: templates([field.get("array_template_ref")]),
        ),
        ("array", "reference"): (f"array of reference ({rtype})", reference_target),
    }
    key = (ftype, item if ftype == "array" else None)
    if key in shapes:
        shown, target = shapes[key]
        return shown, target()
    return (f"array of {item}" if ftype == "array" else ftype), ""


async def _build_data_model_markdown(namespace: str | None = None) -> str:
    """Build a markdown description of the data model. Raises on error."""
    client = get_client()

    # Fetch all active templates (fields are returned inline)
    all_templates: list[dict] = []
    page = 1
    while True:
        data = await client.list_templates(
            namespace=namespace, status="active", latest_only=True,
            page=page, page_size=100,
        )
        all_templates.extend(data.get("items", []))
        if page >= data.get("pages", 1):
            break
        page += 1

    # Fetch all active terminologies
    all_terminologies: list[dict] = []
    page = 1
    while True:
        data = await client.list_terminologies(
            namespace=namespace, page=page, page_size=100,
        )
        items = data.get("items", [])
        # Filter to active only (list_terminologies doesn't have status param)
        all_terminologies.extend(t for t in items if t.get("status") == "active")
        if page >= data.get("pages", 1):
            break
        page += 1

    terminology_names = {
        t["terminology_id"]: t.get("value", t["terminology_id"])
        for t in all_terminologies if t.get("terminology_id")
    }
    template_names = {
        t["template_id"]: t.get("value", t["template_id"])
        for t in all_templates if t.get("template_id")
    }

    # Build markdown output
    lines: list[str] = ["# WIP Data Model"]

    if namespace:
        lines.append(f"\nNamespace: **{namespace}**")

    # --- Templates overview ---
    lines.append(f"\n## Templates ({len(all_templates)})\n")
    if all_templates:
        lines.append("| Template | Label | Fields | Identity Fields | Namespace |")
        lines.append("|----------|-------|--------|-----------------|-----------|")
        for t in sorted(all_templates, key=lambda x: x.get("value", "")):
            value = t.get("value", "?")
            label = t.get("label", "")
            fields = t.get("fields", [])
            identity = ", ".join(t.get("identity_fields", []))
            ns = t.get("namespace", "")
            lines.append(
                f"| {_md_cell(value)} | {_md_cell(label)} | {len(fields)} "
                f"| {_md_cell(identity) or '—'} | {_md_cell(ns)} |"
            )

        # --- Fields per template ---
        lines.append("\n## Fields by Template\n")
        for t in sorted(all_templates, key=lambda x: x.get("value", "")):
            value = t.get("value", "?")
            fields = t.get("fields", [])
            if not fields:
                continue
            lines.append(f"### {value}\n")
            lines.append("| Field | Type | Mandatory | Refers to | Label |")
            lines.append("|-------|------|-----------|-----------|-------|")
            for f in fields:
                ftype, target = _field_type_and_target(f, terminology_names, template_names)
                mandatory = "yes" if f.get("mandatory") else ""
                lines.append(
                    f"| {_md_cell(f.get('name', '?'))} | {_md_cell(ftype)} | {mandatory} "
                    f"| {_md_cell(target)} | {_md_cell(f.get('label'))[:60]} |"
                )
            lines.append("")
    else:
        lines.append("No active templates found.")

    # --- Terminologies ---
    lines.append(f"\n## Terminologies ({len(all_terminologies)})\n")
    if all_terminologies:
        lines.append("| Terminology | Label | Terms | Mutable | Namespace |")
        lines.append("|-------------|-------|-------|---------|-----------|")
        for t in sorted(all_terminologies, key=lambda x: x.get("value", "")):
            value = t.get("value", "?")
            label = t.get("label", "")
            term_count = t.get("term_count", "?")
            mutable = "yes" if t.get("mutable") else ""
            ns = t.get("namespace", "")
            lines.append(
                f"| {_md_cell(value)} | {_md_cell(label)} | {term_count} "
                f"| {mutable} | {_md_cell(ns)} |"
            )
    else:
        lines.append("No active terminologies found.")

    # --- Query conventions ---
    lines.append("\n## Query Conventions\n")
    lines.append("- Use `query_by_template` to list/filter documents of a specific template.")
    lines.append("- Use `search` for cross-template free-text search.")
    lines.append(
        "- A term field holds the value as submitted (any of the term's names, any case); "
        "look the term up with `search_terms` and, in SQL, filter on `<field>_term_id`."
    )
    lines.append(
        "- A reference field holds the value as submitted; in SQL, join on its "
        "`<field>_ref_id` column (the canonical id it resolved to)."
    )
    lines.append("- Use `run_report_query` for SQL aggregations, JOINs, and analytics.")
    lines.append(
        "- PostgreSQL tables live per-namespace: `\"<namespace>\".\"doc_<value>\"`. "
        "Pass `namespace=` to `run_report_query` (unqualified names resolve in that "
        "schema) or schema-qualify."
    )

    return "\n".join(lines)


@mcp.tool()
async def describe_data_model(namespace: str | None = None) -> str:
    """Describe the full data model: all active templates with fields, and terminologies.

    Returns a markdown summary suitable for system prompt injection. Use this to
    understand what data is available before querying. Covers templates (with all
    fields, types, and constraints), terminologies, and query conventions.

    Args:
        namespace: Filter to a specific namespace. Omit for WIP_MCP_DEFAULT_NAMESPACE when set, else every namespace the key can read.
    """
    try:
        return await _build_data_model_markdown(namespace)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def list_namespaces(include_archived: bool = False) -> str:
    """List all WIP namespaces. Namespaces scope all entities (terminologies, templates, documents)."""
    try:
        data = await get_client().list_namespaces(include_archived=include_archived)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def create_namespace(
    prefix: str,
    description: str = "",
    isolation_mode: str = "open",
    deletion_mode: str = "retain",
    inbound_references: str = "closed",
) -> str:
    """Create a new namespace. Namespaces scope all entities (terminologies, templates, documents).

    Args:
        prefix: Unique namespace prefix (e.g., 'finance', 'clintrial', 'dnd'): lowercase
            letters, digits, '-' and '_', starting with a letter or digit, at most 63 characters.
        description: Human-readable description of the namespace's purpose.
        isolation_mode: Outbound references. 'open' (default) may reference any namespace;
            'strict' only itself and allowed_external_refs.
        deletion_mode: 'retain' (default, soft-delete only) or 'full' (allows hard-delete and namespace deletion).
        inbound_references: 'closed' (default) accepts references from other namespaces only
            when the writing key can read this one; 'open' accepts any writer, unless the
            namespace is locked for deletion.
    """
    try:
        data = await get_client().create_namespace(
            prefix=prefix,
            description=description,
            isolation_mode=isolation_mode,
            deletion_mode=deletion_mode,
            inbound_references=inbound_references,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def upsert_namespace(
    prefix: str,
    description: str | None = None,
    isolation_mode: str | None = None,
    deletion_mode: str | None = None,
    allowed_external_refs: list[str] | None = None,
    confirm_enable_deletion: bool = False,
    inbound_references: str | None = None,
) -> str:
    """Upsert a namespace via PUT (idempotent). Creates on missing, updates supplied fields when existing.

    Use for evolving namespace properties without the create-vs-update
    branching in caller code:
    - flipping `deletion_mode` to enable hard-delete before namespace deletion
    - tightening `isolation_mode` (open → strict) to limit what it references
    - adding cross-namespace allow-lists (`allowed_external_refs`) for strict mode
    - opening or closing `inbound_references` (who may reference it)
    - editing `description`

    Only fields explicitly supplied are touched; omitted fields keep their
    existing values on existing namespaces, or take platform defaults on
    create. Always 200 OK (with the standard guard exceptions). Idempotent:
    re-running with the same body is a no-op.

    Safety guards on `deletion_mode`:
    - The 'wip' default namespace cannot be flipped to `full`.
    - Flipping an existing namespace from `retain` to `full` requires
      `confirm_enable_deletion=true`. Without it, the registry returns 400.
      Creating a new namespace with `deletion_mode='full'` is allowed
      directly (no transition to confirm).

    See wip://conventions §"Namespace upsert".

    Args:
        prefix: Namespace prefix to upsert (e.g., 'dev-kb', 'prod').
        description: Human-readable description.
        isolation_mode: Outbound references. 'open' may reference any namespace; 'strict' only
            itself and allowed_external_refs.
        deletion_mode: 'retain' (soft-delete only) or 'full' (allows hard-delete and namespace deletion).
        allowed_external_refs: For strict isolation, allowlist of external namespace prefixes.
        inbound_references: 'closed' accepts references from other namespaces only when the
            writing key can read this one; 'open' accepts any writer, unless the namespace is
            locked for deletion. 'wip' cannot be closed.
        confirm_enable_deletion: Required (set True) when flipping an existing namespace's
            deletion_mode from 'retain' to 'full'. Default False.
    """
    try:
        data = await get_client().upsert_namespace(
            prefix=prefix,
            description=description,
            isolation_mode=isolation_mode,
            deletion_mode=deletion_mode,
            allowed_external_refs=allowed_external_refs,
            confirm_enable_deletion=confirm_enable_deletion,
            inbound_references=inbound_references,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def get_namespace_stats(prefix: str) -> str:
    """Get statistics for a namespace — entity counts by type."""
    try:
        data = await get_client().get_namespace_stats(prefix)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def delete_namespace(
    prefix: str, dry_run: bool = True, force: bool = False
) -> str:
    """Delete a namespace and ALL its data (terminologies, terms, templates, documents, files).

    DESTRUCTIVE — requires deletion_mode='full' on the namespace.
    Always run with dry_run=true first to see the impact report: safe_to_delete
    is true only when the delete would go ahead; refusals names each reason it
    would not (the 'wip' namespace, deletion_mode 'retain', a deletion already
    running), and requires_force says inbound references need force=true.

    Args:
        prefix: Namespace prefix to delete
        dry_run: If true (default), return impact report without making changes
        force: If true, proceed even if other namespaces reference this one
    """
    try:
        data = await get_client().delete_namespace(
            prefix, dry_run=dry_run, force=force
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e, check=(
            f"delete_namespace('{prefix}', dry_run=true): a deletion still running is "
            "refused there as 'locked' (deletion in progress); once it has finished, "
            "the namespace is not found."
        ))


# ===================================================================
# Tools — Namespace grants (CASE-450)
# ===================================================================


@mcp.tool()
async def list_grants(namespace: str) -> str:
    """List permission grants on a namespace (requires admin on it).

    Each grant maps a subject (user email, api_key name, or group) to a
    permission level (read | write | admin). A namespace-scoped API key's
    access on a namespace is its grant there: its namespaces list only caps
    what grants reach. create_api_key writes a grant on each listed
    namespace (read unless grant_permission says otherwise).

    Args:
        namespace: Namespace prefix.
    """
    try:
        data = await get_client().list_grants(namespace)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def create_grant(
    namespace: str,
    subject: str,
    subject_type: str,
    permission: str,
    expires_at: str | None = None,
) -> str:
    """Grant a permission on a namespace (requires admin on it). Upserts:
    an existing grant for the same subject is replaced, with the new level
    and the expiry sent (leaving expires_at out makes it permanent).

    Args:
        namespace: Namespace prefix.
        subject: User email, API key name (bare name, e.g. 'my-app' — an
            'apikey:' prefix is normalized away), or group name.
        subject_type: 'user' | 'api_key' | 'group'.
        permission: 'read' | 'write' | 'admin'.
        expires_at: ISO 8601 expiry, UTC (a value without an offset is read
            as UTC; None = never, which also clears an existing grant's
            expiry). An expiry already past is refused.
    """
    try:
        item: dict = {
            "subject": subject,
            "subject_type": subject_type,
            "permission": permission,
        }
        if expires_at is not None:
            item["expires_at"] = expires_at
        client = get_client()
        result = client._unwrap_single(await client.create_grants(namespace, [item]))
        return json.dumps(result, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def revoke_grant(namespace: str, subject: str, subject_type: str) -> str:
    """Revoke a permission grant on a namespace (requires admin on it).

    Args:
        namespace: Namespace prefix.
        subject: User email, API key name, or group name.
        subject_type: 'user' | 'api_key' | 'group'.
    """
    try:
        data = await get_client().revoke_grants(
            namespace, [{"subject": subject, "subject_type": subject_type}]
        )
        result = data.get("results", [{}])[0]
        return json.dumps(result, indent=2, default=str)
    except Exception as e:
        return _error(e)


# ===================================================================
# Tools — API Key Management
# ===================================================================


@mcp.tool()
async def create_api_key(
    name: str,
    owner: str = "system",
    groups: list[str] | None = None,
    namespaces: list[str] | None = None,
    description: str | None = None,
    expires_at: str | None = None,
    grant_permission: str | None = None,
    reserve: list[dict] | None = None,
) -> str:
    """Create a runtime API key. Returns the plaintext key (shown once, never stored).

    The Registry accepts a new or changed key at once; the other services pick it up within a few seconds where the install runs NATS, otherwise within one key sync (up to 30 s). A 401 from another service right after creating the key means it
    has not arrived there yet: retry shortly, do not recreate the key.

    Args:
        name: Unique name for the key (e.g., 'my-app'). It may not start with
            'apikey:' or contain '/', which no key route could address.
        owner: Owner identifier (default 'system')
        groups: Authorization groups (e.g., ['wip-users']). Empty = no special privileges.
        namespaces: Namespace scope (e.g., ['wip']). None = unrestricted.
        description: Human-readable description
        expires_at: ISO 8601 expiry datetime, UTC (a value without an offset
            is read as UTC; None = never expires). An expiry already past is
            refused (422).
        grant_permission: 'read' | 'write' | 'admin' — the grant the key gets
            on each scoped namespace (requires namespaces). A key's access is
            its grants; the namespaces list only caps it. Creating the key
            writes a grant on every listed namespace: this level, else read
            (admin on a namespace it reserves). For app provisioning you
            almost always want 'write'.
        reserve: namespaces the key reserves, each listed in namespaces:
            [{"prefix": "my-app", "settings": {"deletion_mode": "full"}}].
            The key gets admin on each and can create it (upsert_namespace)
            with exactly those settings; omitted settings take the platform
            defaults. This is an app key for an app wip-deploy does not
            manage; a namespace the install reserves for one of its apps is
            refused. Revoking the key releases each reservation whose
            namespace was never created.
    """
    try:
        data = await get_client().create_api_key(
            name=name,
            owner=owner,
            groups=groups or [],
            namespaces=namespaces,
            description=description,
            expires_at=expires_at,
            grant_permission=grant_permission,
            reserve=reserve,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def list_api_keys(page: int = 1, page_size: int = 50) -> str:
    """List API keys (config-file + runtime), sorted by name, one page at a time.
    No hashes or plaintext exposed.

    The response carries total, page, page_size and pages: when pages > page,
    there are more keys — ask for the next page.

    Args:
        page: Page number (default 1).
        page_size: Keys per page (default 50, max 1000).
    """
    try:
        data = await get_client().list_api_keys(page=page, page_size=page_size)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def revoke_api_key(name: str) -> str:
    """Revoke (hard-delete) a runtime API key. Keys wip-deploy manages (from the install's key file) cannot be revoked here.

    The Registry refuses the key at once; the other services within a few
    seconds where the install runs NATS, otherwise within one key sync (up to 30 s).

    Args:
        name: Name of the runtime key to revoke
    """
    try:
        data = await get_client().revoke_api_key(name)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


# ===================================================================
# Tools — Registry Entries & Synonyms
# ===================================================================


@mcp.tool()
async def get_entry(entry_id: str) -> str:
    """Get full details for a Registry entry — synonyms, composite keys, metadata."""
    try:
        data = await get_client().get_entry(entry_id)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def lookup_entry(
    entry_id: str | None = None,
    namespace: str | None = None,
    entity_type: str | None = None,
    composite_key: dict | None = None,
) -> str:
    """Look up a Registry entry by ID or by composite key.

    Provide either entry_id (lookup by ID) or namespace + entity_type + composite_key
    (lookup by key). Key lookup also searches synonyms.

    A value that is not an entry ID is matched against the values of entries'
    keys, in the namespaces you can read. When several entries carry it, the
    result has status "ambiguous" and lists them in "candidates" instead of
    returning one: pass the canonical ID, or use the key lookup.

    Args:
        entry_id: Look up by entry ID or value code.
        namespace: Namespace for key lookup (e.g., 'wip'); with entry_id, narrows
            the lookup to that namespace (what an ambiguous value asks for).
        entity_type: Entity type for key lookup (e.g., 'terms'); with entry_id,
            narrows the lookup to that type.
        composite_key: Composite key dict for key lookup.
    """
    try:
        client = get_client()
        if entry_id:
            data = await client.lookup_by_id(
                entry_id, namespace=namespace, entity_type=entity_type,
            )
        elif namespace and entity_type and composite_key:
            data = await client.lookup_by_key(namespace, entity_type, composite_key)
        else:
            return "Error: Provide either entry_id, or namespace + entity_type + composite_key."
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def add_synonym(
    target_id: str,
    synonym_composite_key: dict,
    synonym_namespace: str | None = None,
    synonym_entity_type: str | None = None,
) -> str:
    """Add an alternative composite key (synonym) that resolves to an existing entry.

    Use this for external/vendor ID mapping, or mapping multiple identifiers to
    the same canonical entity: put the identifier's source in the key itself,
    e.g. {"erp_id": "SAP-001"}. A synonym is another name for the entry's own
    identity, so it lives in the entry's namespace and has the entry's entity
    type — omit synonym_namespace and synonym_entity_type. If sent, they must
    equal the entry's, or the item is refused (details.rule
    "synonym_scope_mismatch"). A synonym is not a cross-namespace link: to
    reference an entity in another namespace, address it as "NS:VALUE".

    Args:
        target_id: The canonical entry ID to add the synonym to.
        synonym_composite_key: The alternative composite key dict.
        synonym_namespace: Optional; must be the entry's namespace.
        synonym_entity_type: Optional; must be the entry's entity type
            (plural: terminologies, terms, templates, documents, files).
    """
    try:
        data = await get_client().add_synonym(
            target_id=target_id,
            synonym_namespace=synonym_namespace,
            synonym_entity_type=synonym_entity_type,
            synonym_composite_key=synonym_composite_key,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def remove_synonym(
    target_id: str,
    synonym_composite_key: dict,
    synonym_namespace: str | None = None,
    synonym_entity_type: str | None = None,
) -> str:
    """Remove a synonym (alternative composite key) from a Registry entry.

    Args:
        target_id: The entry ID to remove the synonym from.
        synonym_composite_key: The composite key dict to remove.
        synonym_namespace: Namespace of the synonym (default: the entry's).
        synonym_entity_type: Entity type of the synonym (default: the entry's).
    """
    try:
        data = await get_client().remove_synonym(
            target_id=target_id,
            synonym_namespace=synonym_namespace,
            synonym_entity_type=synonym_entity_type,
            synonym_composite_key=synonym_composite_key,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def merge_entries(preferred_id: str, deprecated_id: str) -> str:
    """Merge two Registry entries. The deprecated entry becomes inactive and its
    id resolves to the preferred entry from then on (references already stored
    as the deprecated id keep resolving). Its keys — its id, its primary key and
    its synonyms — move to the preferred entry, so re-registering the deprecated
    identity answers the preferred entry. A key held by a third entry refuses
    the merge (error_code already_exists, the holder in details) and nothing
    is merged. Repeating a completed merge answers merged. One-way.

    Term entries are refused: use merge_terms, which also moves the absorbed
    term's value and names to the survivor — a Registry-only merge would leave
    the absorbed term's value still resolving to it in validation.

    Args:
        preferred_id: The entry ID to keep as canonical.
        deprecated_id: The entry ID to deprecate and merge into the preferred one.
    """
    try:
        data = await get_client().merge_entries(
            preferred_id=preferred_id, deprecated_id=deprecated_id
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


# ===================================================================
# Tools — Terminologies
# ===================================================================


@mcp.tool()
async def list_terminologies(
    namespace: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> str:
    """List terminologies (controlled vocabularies). Examples: COUNTRY, GENDER, DIAGNOSIS_CODE."""
    try:
        data = await get_client().list_terminologies(
            namespace=namespace, page=page, page_size=page_size
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def get_terminology(terminology_id: str, namespace: str | None = None) -> str:
    """Get a terminology by ID or value (e.g., 'COUNTRY' or UUID).

    Args:
        terminology_id: Terminology ID (UUID) or value code.
        namespace: Namespace for value-form lookup (required with
            multi-namespace or privileged keys; single-namespace keys
            derive it). An unscoped value that exists in several
            namespaces is rejected as ambiguous, never resolved to an
            arbitrary namespace's copy.
    """
    try:
        data = await get_client().get_terminology(terminology_id, namespace=namespace)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def get_terminology_by_value(value: str, namespace: str | None = None) -> str:
    """Get a terminology by its value code (e.g., 'COUNTRY', 'GENDER'). Case-sensitive.

    Args:
        value: The terminology value code.
        namespace: Namespace to search in. Omit for WIP_MCP_DEFAULT_NAMESPACE when set, else every namespace the key can read.
    """
    try:
        data = await get_client().get_terminology_by_value(value, namespace=namespace)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def create_terminology(
    value: str,
    label: str,
    namespace: str | None = None,
    description: str | None = None,
    mutable: bool = False,
    unique_names: bool = False,
    on_conflict: str = "error",
) -> str:
    """Create a terminology (controlled vocabulary).

    Args:
        value: Unique code (e.g., 'COUNTRY', 'GENDER'). Convention: UPPER_SNAKE_CASE.
        label: Human-readable name (e.g., 'Country', 'Gender').
        namespace: Namespace to create in. Uses WIP_MCP_DEFAULT_NAMESPACE if omitted.
        description: Optional description of what this terminology contains.
        mutable: If true, terms can be hard-deleted (not just deprecated).
        unique_names: If true, a term write whose name collides with another
            term's value or name is REJECTED (error_code='name_collision').
            Default: collisions are reported as per-item warnings in
            details.name_collisions.
        on_conflict: 'error' (default) fails on an existing value with
            error_code='already_exists'; 'validate' makes the call idempotent —
            identical re-create returns status='unchanged' with the existing ID,
            config drift returns error_code='incompatible_config'.
    """
    try:
        client = get_client()
        namespace = client._ns(namespace)
        kwargs: dict[str, object] = {}
        if description:
            kwargs["description"] = description
        if mutable:
            kwargs["mutable"] = True
        if unique_names:
            kwargs["unique_names"] = True
        data = await client.create_terminology(
            value=value, label=label, namespace=namespace,
            on_conflict=on_conflict, **kwargs
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def create_terminologies_bulk(
    items: list[dict], namespace: str | None = None, on_conflict: str = "error"
) -> str:
    """Create multiple terminologies at once.

    Args:
        items: List of {value, label, description?} objects.
        namespace: Namespace for all items. Omit to use per-item namespace or server default.
        on_conflict: 'error' (default) fails existing values with
            error_code='already_exists'; 'validate' makes re-runs idempotent —
            identical items come back status='unchanged', config drift comes
            back error_code='incompatible_config'. Check per-item
            results[i].status either way.
    """
    try:
        client = get_client()
        _place_in_namespace(items, namespace, client.default_namespace)
        data = await client.create_terminologies(items, on_conflict=on_conflict)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def update_terminology(
    terminology_id: str,
    label: str | None = None,
    description: str | None = None,
    mutable: bool | None = None,
    namespace: str | None = None,
) -> str:
    """Update a terminology's label, description, or mutability.

    Args:
        terminology_id: Terminology ID, value code (e.g., 'COUNTRY'), or synonym.
        label: New label (optional).
        description: New description (optional).
        mutable: Set mutability (optional). Refused while the terminology holds
            any term, active, deprecated or inactive (error_code
            invalid_state, details.rule has_terms).
        namespace: Namespace for value/synonym resolution (required with
            multi-namespace or privileged keys; single-namespace keys derive it).
    """
    try:
        updates: dict[str, object] = {}
        if label is not None:
            updates["label"] = label
        if description is not None:
            updates["description"] = description
        if mutable is not None:
            updates["mutable"] = mutable
        if not updates:
            return "Error: Provide at least one field to update (label, description, mutable)."
        data = await get_client().update_terminology(terminology_id, updates, namespace=namespace)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def delete_terminology(
    terminology_id: str, force: bool = False, hard_delete: bool = False,
    namespace: str | None = None,
) -> str:
    """Delete a terminology. Mutable terminologies are always hard-deleted.
    Immutable ones are soft-deleted unless hard_delete=true (requires namespace deletion_mode='full').

    Soft-delete deactivates the active terms (deprecated terms stay
    deprecated). It is refused while active templates reference the
    terminology (force=true deactivates anyway), and always when that cannot
    be verified (the Template Store does not answer; retry). Hard-delete — which every delete of a mutable terminology is —
    is refused while any template of any status references it, or when that
    cannot be verified; force does not apply to hard-delete.

    Args:
        terminology_id: Terminology ID, value code (e.g., 'COUNTRY'), or synonym.
        force: Deactivate even if templates reference the terminology (soft-delete of an immutable terminology only).
        hard_delete: Permanently remove (requires namespace deletion_mode='full').
    """
    try:
        data = await get_client().delete_terminology(
            terminology_id, force=force, hard_delete=hard_delete,
            namespace=namespace,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def restore_terminology(
    terminology_id: str, restore_terms: bool = True,
    namespace: str | None = None,
) -> str:
    """Restore a previously deactivated terminology back to active status.

    Args:
        terminology_id: Terminology ID, value code (e.g., 'COUNTRY'), or synonym.
        restore_terms: Also reactivate its inactive terms (default: true) — those deactivated with it and those soft-deleted on their own. Deprecated terms stay deprecated.
    """
    try:
        data = await get_client().restore_terminology(
            terminology_id, restore_terms=restore_terms,
            namespace=namespace,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


# ===================================================================
# Tools — Terms
# ===================================================================


@mcp.tool()
async def list_terms(
    terminology_id: str,
    search: str | None = None,
    page: int = 1,
    page_size: int = 50,
    namespace: str | None = None,
) -> str:
    """List terms in a terminology. Use search to filter by value/label/alias.

    Args:
        terminology_id: Terminology ID (UUID) or value (e.g., 'COUNTRY').
        search: Optional search string to filter terms.
        namespace: Namespace for value-form lookup (required with
            multi-namespace or privileged keys; single-namespace keys
            derive it). An unscoped value that exists in several
            namespaces is rejected as ambiguous, never resolved to an
            arbitrary namespace's copy.
    """
    try:
        data = await get_client().list_terms(
            terminology_id=terminology_id,
            search=search,
            page=page,
            page_size=page_size,
            namespace=namespace,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def get_term(
    term_id: str, namespace: str | None = None, terminology: str | None = None
) -> str:
    """Get a term by canonical UUID, qualified value, or field form.

    Args:
        term_id: Canonical UUID, fully qualified 'ns:terminology:value',
            or — with terminology set — the OPAQUE raw term value (never
            colon-parsed). The 2-part 'TERMINOLOGY:VALUE' shorthand is
            rejected (422): a value that itself contains ':' (OBO ids
            like GO:0000278) cannot be distinguished from it.
        namespace: Namespace for value/synonym resolution (required with
            multi-namespace or privileged keys; single-namespace keys derive it).
            Not needed when terminology is given as its id or 'ns:VALUE'.
        terminology: Terminology scoping a value-form identifier — the
            preferred way to address a term by value. Its id, 'ns:VALUE',
            or its value.
    """
    try:
        data = await get_client().get_term(
            term_id, namespace=namespace, terminology=terminology
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def create_terms(
    terminology_id: str,
    terms: list[dict],
    on_conflict: str = "error",
    namespace: str | None = None,
) -> str:
    """Create terms in a terminology.

    Args:
        terminology_id: Terminology ID (UUID), value (e.g., 'COUNTRY'),
            'ns:VALUE', or any Registry synonym.
        terms: List of term objects. Each must have 'value' and 'label'.
            Optional: 'description', 'names' (typed names: each with
            'value', optional 'type' from _NAME_TYPES, 'language',
            'source', 'preferred'), 'aliases' (plain strings — become
            untyped names). A names-rule violation (exact duplicate,
            name equal to the term's value, unknown type, preferred
            conflict) rejects that item with error_code='invalid_names'.
        on_conflict: Single-term calls only: 'error' (default) fails on an
            existing value with error_code='already_exists'; 'validate' makes
            the call idempotent — identical re-create returns
            status='unchanged', config drift returns
            error_code='incompatible_config'. Multi-term calls
            skip duplicates regardless (status='skipped').
        namespace: Namespace a terminology value is resolved in. Omit to use
            WIP_MCP_DEFAULT_NAMESPACE.

    Example:
        create_terms("T-xxx", [
            {"value": "GB", "label": "United Kingdom", "aliases": ["UK", "Britain"]},
            {"value": "RO4876646", "names": [
                {"value": "bevacizumab", "type": "INN", "preferred": True},
                {"value": "Avastin", "type": "TRADE_GLOBAL"}
            ]}
        ])
    """
    try:
        data = await get_client().create_terms(
            terminology_id=terminology_id, terms=terms, on_conflict=on_conflict,
            namespace=namespace,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def reconcile_terminology(
    terminology_id: str,
    terms: list[dict],
    on_missing: str = "ignore",
    successors: dict | None = None,
    deprecation_reason: str | None = None,
    dry_run: bool = True,
    namespace: str | None = None,
) -> str:
    """Make a terminology match a full desired term set — with a preview.

    The natural operation for an externally sourced vocabulary: submit the
    complete desired list, get the diff (created / updated with changed
    fields / deprecated / errors; unchanged terms are counted, not
    listed), then apply it. dry_run=true is the DEFAULT — writing is the
    explicit choice (pass dry_run=false).

    Semantics: terms are keyed by exact value; the snapshot is
    authoritative for label and names. description and parent_term_id
    change only when the snapshot item names them: omitted keeps the stored
    value, an explicit null clears it (RFC 7396, like update_term).
    sort_order applies when the item names it (0 included). Re-runs of the same
    snapshot are idempotent; metadata is honored on create, never
    rewritten. Active
    terms absent from the snapshot are DEPRECATED (never deleted) and only
    under on_missing='deprecate', optionally with successors (which may
    themselves be new in the snapshot). A snapshot value matching a
    deprecated/inactive term errors with 'exists_inactive' — reconcile
    does not reactivate retired terms.

    Args:
        terminology_id: Terminology ID (UUID) or value.
        terms: The complete desired term set — same shape as create_terms
            items (value required; label, description, names, aliases,
            sort_order, parent_term_id, metadata optional).
        on_missing: 'ignore' (default) counts absent terms; 'deprecate'
            retires them.
        successors: Absent value -> successor value map for deprecations.
        deprecation_reason: Reason recorded on deprecated terms.
        dry_run: true (default) returns the plan without writing.
        namespace: Namespace for synonym resolution.
    """
    try:
        data = await get_client().reconcile_terminology(
            terminology_id=terminology_id, terms=terms, on_missing=on_missing,
            successors=successors, deprecation_reason=deprecation_reason,
            dry_run=dry_run, namespace=namespace,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def search_terms(
    query: str,
    terminology: str | None = None,
    namespace: str | None = None,
    mode: str = "prefix",
    limit: int = 20,
    statuses: str | None = None,
    rollup: str = "none",
) -> str:
    """Ranked term search — the typeahead surface: type a name, get ranked candidates.

    Searches a term's value, label and every name (typed aliases, trade
    names, translated labels). Each hit carries the exact string that
    matched, where it matched (value | label | alias — with the name's
    type and language for alias hits), and a rank: exact > prefix >
    word-start > substring, then value > label > preferred name > name.
    Matching is always case-insensitive and LITERAL (no regex). Exact mode
    returns every candidate up to `limit` — two terms sharing a name both appear, which
    makes it the ambiguity-inspection surface; strict one-answer
    resolution stays with validate_term_value.

    Args:
        query: The search string.
        terminology: Terminology ID or value to scope the search; omit for
            namespace-wide.
        namespace: Namespace to search (derived for single-namespace keys;
            required otherwise).
        mode: 'exact' | 'prefix' (default — typeahead) | 'word-start' | 'substring'.
        limit: Maximum hits (default 20, cap 100).
        statuses: Comma-separated statuses (default 'active').
        rollup: 'root' replaces each hit with its root is_a ancestor,
            deduped — a trade name returns the molecule.
    """
    try:
        data = await get_client().search_terms(
            query=query, terminology=terminology, namespace=namespace,
            mode=mode, limit=limit, statuses=statuses, rollup=rollup,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def validate_term_value(
    terminology: str, value: str, namespace: str | None = None,
) -> str:
    """Validate whether a value exists in a terminology. Use to test term resolution.

    Args:
        terminology: The terminology: its ID, value (e.g. 'COUNTRY'), 'ns:VALUE'
            (e.g. 'wip:COUNTRY' for a shared vocabulary) or a Registry synonym.
            A value resolves in `namespace` only, never in another namespace.
        value: The term value to validate.
        namespace: Namespace the terminology resolves in (derived for
            single-namespace keys; WIP_MCP_DEFAULT_NAMESPACE when omitted).
    """
    try:
        data = await get_client().validate_term(
            terminology=terminology, value=value, namespace=namespace,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def update_term(
    term_id: str,
    label: str | None = None,
    names: list[dict] | None = None,
    aliases: list[str] | None = None,
    description: str | None = None,
    sort_order: int | None = None,
    clear: list[str] | None = None,
    namespace: str | None = None,
    terminology: str | None = None,
) -> str:
    """Update a term's label, names, description, or sort order.

    Args:
        term_id: Canonical UUID, fully qualified 'ns:terminology:value',
            or — with terminology set — the OPAQUE raw term value (never
            colon-parsed). The ambiguous 2-part 'TERMINOLOGY:VALUE'
            shorthand is rejected (422) on write doors: it could silently
            select the wrong term when the value contains ':'.
        label: New label (optional). Omitted or null leaves it unchanged; to
            clear it (display falls back to the term's value) pass
            clear=['label'].
        names: Full replacement names list (optional). Each entry: 'value',
            optional 'type' (from _NAME_TYPES), 'language', 'source',
            'preferred'. Mutually exclusive with aliases. Pass [] to
            remove all names (null is rejected).
        aliases: Plain-string update (optional): replaces only the untyped,
            language-less names; typed and language names survive.
        description: New description (optional).
        sort_order: New sort order (optional).
        clear: Field names to CLEAR: any of 'description', 'label',
            'parent_term_id' (removed; label display falls back to the
            value) or 'sort_order' (reset to 0). Sent as explicit nulls —
            RFC 7396 semantics, matching document PATCH; an omitted field
            is always unchanged.
        terminology: Terminology scoping a value-form term_id — the
            preferred way to address a term by value.
    """
    try:
        updates: dict = {}
        clearable = {"description", "label", "parent_term_id", "sort_order"}
        for field in clear or []:
            if field not in clearable:
                return (
                    f"Error: '{field}' is not clearable. "
                    f"Clearable: {sorted(clearable)}."
                )
            updates[field] = None
        if label is not None:
            updates["label"] = label
        if names is not None:
            updates["names"] = names
        if aliases is not None:
            updates["aliases"] = aliases
        if description is not None:
            updates["description"] = description
        if sort_order is not None:
            updates["sort_order"] = sort_order
        if not updates:
            return "Error: Provide at least one field to update."
        data = await get_client().update_term(
            term_id, updates, namespace=namespace, terminology=terminology,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def delete_term(
    term_id: str, hard_delete: bool = False, namespace: str | None = None,
    terminology: str | None = None,
) -> str:
    """Delete a term. Soft-delete (deactivate) by default.
    Terms in mutable terminologies are always hard-deleted.
    Set hard_delete=true to permanently remove from immutable terminologies
    (requires namespace deletion_mode='full').

    Args:
        term_id: Canonical UUID, fully qualified 'ns:terminology:value',
            or — with terminology set — the OPAQUE raw term value (never
            colon-parsed). The ambiguous 2-part 'TERMINOLOGY:VALUE'
            shorthand is rejected (422) on write doors: it could silently
            delete the wrong term when the value contains ':'.
        hard_delete: Permanently remove (requires namespace deletion_mode='full').
        terminology: Terminology scoping a value-form term_id — the
            preferred way to address a term by value.
    """
    try:
        data = await get_client().delete_term(
            term_id, hard_delete=hard_delete, namespace=namespace,
            terminology=terminology,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def deprecate_term(
    term_id: str,
    reason: str,
    replaced_by_term_id: str | None = None,
    namespace: str | None = None,
    terminology: str | None = None,
) -> str:
    """Deprecate a term with a reason and optional replacement pointer.

    Deprecated terms remain queryable but are flagged as superseded.
    Use this instead of delete when the term was valid historically but
    has been replaced by a better term.

    Args:
        term_id: Canonical UUID, fully qualified 'ns:terminology:value',
            or — with terminology set — the OPAQUE raw term value (never
            colon-parsed). The ambiguous 2-part 'TERMINOLOGY:VALUE'
            shorthand is rejected (422) on write doors.
        reason: Reason for deprecation (e.g., 'Merged with COUNTRY').
        replaced_by_term_id: Replacement term (optional); same accepted
            forms as term_id, and the terminology scope applies to it too.
            It must be an active term of the same terminology, not the
            term itself — anything else is refused (reference_violation).
        terminology: Terminology scoping value-form identifiers — the
            preferred way to address terms by value.
    """
    try:
        data = await get_client().deprecate_term(
            term_id=term_id, reason=reason,
            replaced_by_term_id=replaced_by_term_id,
            namespace=namespace, terminology=terminology,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def merge_terms(
    survivor_term_id: str,
    absorbed_term_id: str,
    reason: str | None = None,
    namespace: str | None = None,
    terminology: str | None = None,
) -> str:
    """Absorb one term into another of the same terminology.

    From then on the absorbed term's value and names resolve to the
    survivor — in validation, in new documents and through the Registry
    (its id and 'ns:terminology:value' key). The absorbed term is deprecated
    with replaced_by = survivor and its value and names become names of the
    survivor. Existing documents keep the absorbed term's id (history is not
    rewritten). A merge that cannot complete changes nothing. This is the
    way to merge terms: merge_entries refuses term entries.

    Args:
        survivor_term_id: The term that remains. Canonical UUID, fully
            qualified 'ns:terminology:value', or — with terminology set —
            the opaque raw term value.
        absorbed_term_id: The term absorbed into the survivor; same forms.
        reason: Recorded as the absorbed term's deprecation reason.
        terminology: Terminology scoping value-form identifiers.

    The result's details list the names the survivor gained, and any name
    the survivor now shares with a third term (name_collisions).
    """
    try:
        data = await get_client().merge_terms(
            survivor_term_id=survivor_term_id, absorbed_term_id=absorbed_term_id,
            reason=reason, namespace=namespace, terminology=terminology,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


# ===================================================================
# Tools — Ontology (Relations)
# ===================================================================


@mcp.tool()
async def get_term_hierarchy(
    term_id: str,
    direction: str = "children",
    relation_type: str | None = None,
    max_depth: int = 10,
    namespace: str | None = None,
    terminology: str | None = None,
) -> str:
    """Traverse ontology relations for a term.

    Args:
        term_id: Canonical UUID, fully qualified 'ns:terminology:value',
            or — with terminology set — the OPAQUE raw term value (never
            colon-parsed). The 2-part 'TERMINOLOGY:VALUE' shorthand is
            rejected (422).
        direction: One of 'children', 'parents', 'ancestors', 'descendants'.
        relation_type: Relation type to follow (is_a, part_of, has_part, etc.).
            Defaults to is_a. Exactly one type is followed per call — there is
            no 'all types' mode; use list_term_relations for unfiltered relations.
        max_depth: Max traversal depth, for ancestors/descendants only.
            children/parents are direct neighbors (always depth 1).
        namespace: Namespace to query in. Omit to use server default.
        terminology: Terminology scoping a value-form term_id (see term_id).
    """
    try:
        client = get_client()
        data: list[dict] | dict
        if direction == "children":
            data = await client.get_term_children(
                term_id, relation_type=relation_type, namespace=namespace,
                terminology=terminology,
            )
        elif direction == "parents":
            data = await client.get_term_parents(
                term_id, relation_type=relation_type, namespace=namespace,
                terminology=terminology,
            )
        elif direction == "ancestors":
            data = await client.get_term_ancestors(
                term_id,
                relation_type=relation_type,
                max_depth=max_depth,
                namespace=namespace,
                terminology=terminology,
            )
        elif direction == "descendants":
            data = await client.get_term_descendants(
                term_id,
                relation_type=relation_type,
                max_depth=max_depth,
                namespace=namespace,
                terminology=terminology,
            )
        else:
            return "Error: direction must be children, parents, ancestors, or descendants"
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def create_term_relations(
    term_relations: list[dict],
    namespace: str | None = None,
) -> str:
    """Create ontology relations between terms.

    Args:
        term_relations: List of {source_term_id, target_term_id,
            relation_type} plus optional per-item source_terminology /
            target_terminology.
            source_term_id / target_term_id: canonical UUID, bare
                colon-free value (e.g., 'ALZHEIMERS_DISEASE'), fully
                qualified 'ns:terminology:value', or — with the matching
                per-item terminology field set — the OPAQUE raw value
                (never colon-parsed). The ambiguous 2-part
                'TERMINOLOGY:VALUE' shorthand is rejected (422): a
                wrong-hit here would create an edge between wrong terms.
            source_terminology / target_terminology: terminology scoping
                the respective endpoint's value form — per-item because
                an edge's two endpoints may live in different
                terminologies.
            relation_type: seeded defaults (not a fixed set — apps can add more,
                OBO import auto-creates any type it references): is_a, has_subtype,
                part_of, has_part, maps_to, mapped_from, related_to, finding_site,
                causative_agent, regulates, positively_regulates, negatively_regulates.
        namespace: Namespace to create in. Omit to use server default.

    Example:
        create_term_relations([{
            "source_term_id": "GO:0000228",
            "source_terminology": "GO_SLIM",
            "relation_type": "is_a",
            "target_term_id": "GO:0005694",
            "target_terminology": "GO_SLIM"
        }])
    """
    try:
        data = await get_client().create_term_relations(term_relations, namespace=namespace)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def list_term_relations(
    term_id: str,
    direction: str = "outgoing",
    relation_type: str | None = None,
    namespace: str | None = None,
    terminology: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> str:
    """List ontology relations for a specific term.

    Args:
        term_id: Canonical UUID, fully qualified 'ns:terminology:value',
            or — with terminology set — the OPAQUE raw term value (never
            colon-parsed). The 2-part 'TERMINOLOGY:VALUE' shorthand is
            rejected (422).
        direction: 'outgoing' (this term is source), 'incoming' (this term is target), or 'both'.
        relation_type: Filter by type (is_a, part_of, etc.). None = all types.
        namespace: Namespace to query in. Omit to use server default.
        terminology: Terminology scoping a value-form term_id (see term_id).
        page: Page number.
        page_size: Results per page (max 1000).
    """
    try:
        data = await get_client().list_term_relations(
            term_id=term_id, direction=direction,
            relation_type=relation_type, namespace=namespace,
            terminology=terminology,
            page=page, page_size=page_size,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def delete_term_relations(
    term_relations: list[dict],
    namespace: str | None = None,
    hard_delete: bool = False,
) -> str:
    """Delete ontology relations between terms.

    Args:
        term_relations: List of {source_term_id, target_term_id,
            relation_type} plus optional per-item source_terminology /
            target_terminology.
            source_term_id / target_term_id: canonical UUID, bare
                colon-free value (e.g., 'ALZHEIMERS_DISEASE'), fully
                qualified 'ns:terminology:value', or — with the matching
                per-item terminology field set — the OPAQUE raw value
                (never colon-parsed). The ambiguous 2-part
                'TERMINOLOGY:VALUE' shorthand is rejected (422): a
                wrong-hit here would delete the wrong edge.
            source_terminology / target_terminology: terminology scoping
                the respective endpoint's value form.
            relation_type: is_a, part_of, has_part, etc.
        namespace: Namespace to delete from. Omit to use server default.
        hard_delete: Permanently remove (requires namespace deletion_mode='full').

    Example:
        delete_term_relations([{
            "source_term_id": "ALZHEIMERS_DISEASE",
            "target_term_id": "NEUROLOGY",
            "relation_type": "is_a"
        }])
    """
    try:
        data = await get_client().delete_term_relations(
            term_relations, namespace=namespace, hard_delete=hard_delete,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


# ===================================================================
# Tools — Templates
# ===================================================================


@mcp.tool()
async def list_templates(
    namespace: str | None = None,
    status: str | None = None,
    latest_only: bool = True,
    page: int = 1,
    page_size: int = 50,
) -> str:
    """List templates (document schemas).

    Args:
        namespace: Filter by namespace.
        status: Filter by status: 'active', 'inactive', 'draft'.
        latest_only: If true, return only the latest version of each template.
    """
    try:
        data = await get_client().list_templates(
            namespace=namespace,
            status=status,
            latest_only=latest_only,
            page=page,
            page_size=page_size,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def get_template(
    template_id: str,
    version: int | None = None,
    namespace: str | None = None,
    portable: bool = False,
) -> str:
    """Get a template by ID. Returns the resolved template (with inherited fields).

    Args:
        template_id: Template ID, value code (e.g., 'PERSON'), or synonym.
        version: Specific version number. None = latest.
        portable: If true, references (terminology_ref, target_templates,
            extends, ...) are returned as portable value names instead of
            this instance's UUIDs — required when writing seed files or any
            export meant to re-create the template on another instance.
    """
    try:
        data = await get_client().get_template(
            template_id=template_id, version=version, namespace=namespace,
            portable=portable,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def get_template_by_value(
    value: str, namespace: str | None = None, portable: bool = False,
) -> str:
    """Get a template by its value code (e.g., 'BANK_TRANSACTION', 'PATIENT_RECORD').

    Args:
        portable: If true, references are returned as portable value names
            instead of this instance's UUIDs — required for seed files.
    """
    try:
        data = await get_client().get_template_by_value(
            value=value, namespace=namespace, portable=portable
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def get_template_raw(
    template_id: str, namespace: str | None = None, portable: bool = False,
) -> str:
    """Get a template WITHOUT inheritance resolution. Shows only fields defined directly on this template.

    Args:
        template_id: Template ID, value code (e.g., 'PERSON'), or synonym.
        portable: If true, references are returned as portable value names
            instead of this instance's UUIDs — required for seed files.
    """
    try:
        data = await get_client().get_template_raw(
            template_id, namespace=namespace, portable=portable
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def create_template(template: dict, namespace: str | None = None) -> str:
    """Create a template (document schema). This is an UPSERT keyed on the
    template's name: if (namespace, value) already exists, an identical
    definition returns status='unchanged', and any difference creates the
    NEXT VERSION with a structured diff in the result — check the returned
    status; a same-name create versions instead of erroring, except a
    draft (status='draft'), which fails with 'already_exists'. Changing
    identity_fields (or usage/versioned) is rejected — declare a new value
    instead. The old version stays active alongside the new one. See
    wip://conventions for versioning behaviour and deactivation.

    Args:
        template: Template definition. Required fields:
            - value: Unique code (e.g., 'BANK_TRANSACTION'). UPPER_SNAKE_CASE.
            - label: Display name.
            - fields: List of field definitions.
        namespace: Namespace. Omit to use template's namespace field or server default.

        Optional:
            - description: What this template represents.
            - extends: Parent template value to inherit from.
            - extends_version: Pin to specific parent version.
            - identity_fields: List of field names for deduplication.
              Choose carefully — see wip://conventions for pitfalls.
            - header_fields: List of fields to surface in peer/header
              projections. Bare names target data.<name>;
              `metadata.custom.<name>` paths also allowed. Empty →
              projection falls back to identity_fields.
            - renames: {new_field: old_field} — when this create versions
              an existing template, DECLARE renamed fields here. An
              undeclared rename is indistinguishable from drop+add: the
              old column's data is stranded instead of migrating
              losslessly and mapping in reporting. Identity fields cannot
              be renamed. Rejected on a first version. Test the change
              against live documents FIRST with
              validate_template_candidate — iterate there instead of
              minting throwaway versions.
            - reporting.cross_version_view: opt-in combined reporting view
              across template versions — {"versions": "all"|[ints],
              "columns": {target: {"from": source} | {}}}. Declared
              renames feed the column mappings.
            - status: 'active' (default) or 'draft' (skip validation).

        Field definition: {
            name: str,          # field name
            label: str,         # display label
            type: str,          # string, number, integer, boolean, date, datetime, term, reference, file, array, object
            mandatory: bool,    # whether the field is required (NOTE: "mandatory", not "required")
            terminology_ref: str,  # for type=term: the terminology (id, value or ns:VALUE)
            reference_type: str,   # for type=reference: document, term, terminology or template
            target_templates: [str],  # for reference_type=document: allowed target templates
            template_ref: str,     # for type=object: the template of the nested object
            semantic_type: str,  # email, url, latitude, longitude, percentage, duration, geo_point
            ...
        }

    IMPORTANT field naming:
        - Use "mandatory" (not "required") for required fields
        - Use "terminology_ref" (not "terminology_id") for term fields
        - A reference field is type "reference" with "reference_type" and, for
          documents, "target_templates"; "template_ref" is for "object" fields

    Example:
        create_template({
            "value": "PATIENT",
            "label": "Patient Record",
            "namespace": "wip",
            "identity_fields": ["email"],
            "fields": [
                {"name": "name", "label": "Full Name", "type": "string", "mandatory": true},
                {"name": "email", "label": "Email", "type": "string", "mandatory": true, "semantic_type": "email"},
                {"name": "gender", "label": "Gender", "type": "term", "mandatory": true, "terminology_ref": "T-xxx"}
            ]
        })
    """
    try:
        client = get_client()
        _place_in_namespace([template], namespace, client.default_namespace)
        data = await client.create_template(template)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        err = str(e)
        # The code, from servers that send one; the message for older ones.
        if getattr(e, "error_code", None) == "already_exists" or "already exists" in err:
            return f"{_error(e)}\n\nTo add or modify fields on an existing template, use update_template(template_id, {{\"fields\": [...]}}) instead. This creates a new version."
        return _error(e)


@mcp.tool()
async def create_templates_bulk(templates: list[dict], namespace: str | None = None) -> str:
    """Create multiple templates. Use status: 'draft' for circular dependencies, then activate.

    Updates create new versions — old versions stay active. See wip://conventions.

    Args:
        templates: List of template definitions.
        namespace: Namespace for all templates. Omit to use per-template namespace or server default.
    """
    try:
        client = get_client()
        _place_in_namespace(templates, namespace, client.default_namespace)
        data = await client.create_templates(templates)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def create_edge_type(
    value: str,
    label: str,
    source_templates: list[str],
    target_templates: list[str],
    fields: list[dict],
    namespace: str | None = None,
    description: str | None = None,
    versioned: bool = True,
    identity_fields: list[str] | None = None,
    rules: list[dict] | None = None,
) -> str:
    """Create an edge type — the schema for a class of relationships between documents.

    An edge type is stored as a template with `usage: 'relationship'`. Examples:
    EMPLOYEE_MANAGES (EMPLOYEE → EMPLOYEE), ORDER_CONTAINS (ORDER → PRODUCT),
    EXPERIMENT_INPUT (EXPERIMENT → MOLECULE).

    Documents created against an edge type get extra validation (the source
    must be in the edge's own namespace; the target passes the reference
    gates like any reference) plus dedicated query
    endpoints (`get_document_relationships`, `traverse_documents`) and Postgres
    reporting columns (`source_ref_id`, `target_ref_id`).

    This tool is the documented happy path. The legacy route (`create_template`
    with `usage: 'relationship'` set manually) still works but doesn't get
    early contract validation.

    Args:
        value: Edge type code (e.g., 'EMPLOYEE_MANAGES'). UPPER_SNAKE_CASE,
            unique within namespace.
        label: Human-readable name (e.g., 'Employee manages employee').
        source_templates: Non-empty list of templates allowed as the source
            endpoint — each a value, canonical ID, or ns:VALUE, e.g.
            ['EMPLOYEE']. Stored and served as two-half entries
            {lookup_value, resolved}: the submitted anchor kept verbatim plus
            the canonical id the platform resolves it to.
        target_templates: Non-empty list of templates allowed as the target
            endpoint, same forms. e.g. ['EMPLOYEE'] (self-ref OK).
        fields: Field definitions. MUST include two `reference_type: document`
            fields named exactly `source_ref` and `target_ref`. Their
            `target_templates` constraint is derived from the template-level
            declaration when the template is served — do not supply it
            (whatever is sent there is discarded). Add edge-property fields
            (e.g. `since`, `role`, `quantity`) as needed.
        namespace: Namespace. Omit to use server default.
        description: Optional description of what this edge type represents.
        versioned: True (default) means updates create new versions
            (standard lifecycle). False means updates overwrite in place;
            documents stay at version=1 forever, no history is preserved.
            **Immutable after creation** — see PoNIF #8 (`wip://ponifs`).
        identity_fields: Optional. **Default is `[source_ref, target_ref]`**
            (deduplicates edges by endpoint pair). Required for
            `versioned: false` to work as documented in PoNIF #8 —
            without identity dedup, "duplicate writes overwrite in
            place" can't fire (every duplicate becomes a new document).
            Add a third field (e.g. `role`, `timepoint`) to allow
            multiple distinct edges between the same pair. Pass `[]`
            explicitly to opt out into truly append-only semantics
            (rare; conflicts with `versioned: false`).
        rules: Optional cross-field validation rules.

    Validation (raises before hitting template-store):
        - source_templates non-empty
        - target_templates non-empty
        - fields contains a `source_ref` reference field with reference_type=document
        - fields contains a `target_ref` reference field with the same shape

    Example:
        create_edge_type(
            value="EMPLOYEE_MANAGES",
            label="Employee manages employee",
            source_templates=["EMPLOYEE"],
            target_templates=["EMPLOYEE"],
            fields=[
                {"name": "source_ref", "label": "Manager", "type": "reference",
                 "reference_type": "document", "mandatory": True},
                {"name": "target_ref", "label": "Direct Report", "type": "reference",
                 "reference_type": "document", "mandatory": True},
                {"name": "since", "label": "Since", "type": "date"},
                {"name": "reporting_type", "label": "Reporting Type", "type": "term",
                 "terminology_ref": "REPORTING_TYPE"},
            ],
        )
    """
    # Local validation — better error messages than letting template-store
    # reject the bulk POST after a round-trip.
    errors: list[str] = []
    if not source_templates:
        errors.append("source_templates is required and must be non-empty")
    if not target_templates:
        errors.append("target_templates is required and must be non-empty")

    field_names = {f.get("name") for f in fields if isinstance(f, dict)}
    for required_field, expected_targets in (
        ("source_ref", source_templates),
        ("target_ref", target_templates),
    ):
        if required_field not in field_names:
            errors.append(
                f"fields must include a `{required_field}` reference field "
                f"(reference_type='document', target_templates={expected_targets})"
            )
            continue
        ref_field = next(
            (f for f in fields if isinstance(f, dict) and f.get("name") == required_field),
            None,
        )
        if ref_field is None:
            continue
        if ref_field.get("type") != "reference":
            errors.append(f"`{required_field}` must have type='reference'")
        if ref_field.get("reference_type") != "document":
            errors.append(f"`{required_field}` must have reference_type='document'")
        # The field-level target_templates is a projection derived from the
        # template-level declaration when the template is served; whatever a
        # caller supplies here is discarded on write, so no mirror check —
        # disagreement is not a representable state.

    if errors:
        return "Edge-type contract validation failed:\n  - " + "\n  - ".join(errors)

    template = {
        "value": value,
        "label": label,
        "usage": "relationship",
        "source_templates": list(source_templates),
        "target_templates": list(target_templates),
        "versioned": versioned,
        "fields": fields,
    }
    if description is not None:
        template["description"] = description
    # CASE-288: substitute the documented default when the caller
    # didn't pass identity_fields. Distinguish None (use default)
    # from [] (explicit append-only opt-out, rare). PoNIF #8's
    # versioned=false overwrite-in-place contract relies on identity
    # dedup firing — without [source_ref, target_ref] as the default,
    # the docstring's promise and the PoNIF would be silent contract
    # violations.
    if identity_fields is None:
        template["identity_fields"] = ["source_ref", "target_ref"]
    else:
        template["identity_fields"] = list(identity_fields)
    if rules is not None:
        template["rules"] = list(rules)

    try:
        client = get_client()
        _place_in_namespace([template], namespace, client.default_namespace)
        data = await client.create_template(template)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        err = str(e)
        # The code, from servers that send one; the message for older ones.
        if getattr(e, "error_code", None) == "already_exists" or "already exists" in err:
            return (
                f"{_error(e)}\n\nTo evolve an existing edge type, use "
                f"update_template — it creates a new version. `usage` and "
                f"`versioned` are immutable after creation. The endpoint "
                f"lists (`source_templates`, `target_templates`) can be "
                f"widened in place with add_edge_type_endpoints, not narrowed."
            )
        return _error(e)


@mcp.tool()
async def update_template(
    template_id: str, updates: dict, namespace: str | None = None,
) -> str:
    """Update a template by creating a new version. Use this to add/remove/modify fields.

    The template_id stays the same across versions — only the version number increments.
    Existing documents are unaffected (they reference the version they were created with).
    New documents will validate against the latest version by default.

    Args:
        template_id: Template ID, value code (e.g., 'PERSON'), or synonym.
        updates: Fields to change. Only include fields you want to modify:
            - label: New display label
            - description: New description
            - fields: Complete field list (replaces all fields — include unchanged ones too)
            - identity_fields: must equal the current list — a change is
              rejected (identity_fields_immutable); changing identity is a
              fork, so create a new template value instead
            - header_fields: Updated peer-projection fields.
              Bare names target data.<name>; `metadata.custom.<name>`
              paths allowed. Empty → projection falls back to
              identity_fields.
            - extends: New parent template
            - rules: Updated validation rules
            - metadata: Updated metadata
            - reporting: Updated reporting config

    Example — add a field to an existing template:
        1. get_template(template_id) to see current fields
        2. update_template(template_id, {
               "fields": [... existing fields ..., {"name": "new_field", "label": "New", "type": "string"}]
           })

    Returns version info: template_id, value, version (new), is_new_version, previous_version.
    """
    try:
        data = await get_client().update_template(template_id, updates, namespace=namespace)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def activate_template(
    template_id: str,
    namespace: str | None = None,
    dry_run: bool = False,
) -> str:
    """Activate a draft template. Validates all references and cascades to referenced drafts.

    Args:
        template_id: Template ID, value code (e.g., 'PERSON'), or synonym.
        namespace: Namespace scope.
        dry_run: If true, validate without activating.
    """
    try:
        data = await get_client().activate_template(
            template_id=template_id, namespace=namespace, dry_run=dry_run
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def deactivate_template(
    template_id: str,
    version: int | None = None,
    force: bool = False,
    hard_delete: bool = False,
    namespace: str | None = None,
) -> str:
    """Delete a template version. Soft-delete (deactivate) by default.
    Set hard_delete=true to permanently remove (requires namespace deletion_mode='full').

    `version` is REQUIRED for a soft-delete: the store rejects a
    version-less deactivate (the old default targeted the LATEST version,
    which silently retires the wrong one right after a version event — the
    common intent there is retiring the PREVIOUS version). The rejection
    lists the template's versions and statuses so you can pick. Only
    hard_delete=true may omit version, meaning: remove ALL versions.

    Blocked if other templates extend it.
    Soft-delete: refused while active documents are on that version (documents
    on other versions do not count; migrate them with migrate_documents);
    force=true deactivates anyway.
    Hard-delete: refused while any document (of any status) references it,
    or when that cannot be verified; force does not override this. Delete
    the documents first.

    Args:
        template_id: Template ID, value code (e.g., 'PERSON'), or synonym.
        version: The version to retire. Required for soft-delete; omit only
            with hard_delete=true (removes all versions).
        force: Soft-delete only: deactivate even if active documents exist.
        hard_delete: Permanently remove (requires namespace deletion_mode='full').
    """
    try:
        data = await get_client().deactivate_template(
            template_id=template_id, version=version, force=force,
            hard_delete=hard_delete, namespace=namespace,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def reactivate_template(
    template_id: str,
    version: int,
    namespace: str | None = None,
) -> str:
    """Reactivate a soft-deleted (inactive) template version — the inverse of
    deactivate_template. Restores a specific inactive version to active so
    documents pinned to it can be updated again.

    `version` is required: reactivate targets a known frozen version (unlike
    activate_template, which is draft-only and operates on the latest version).
    Idempotent on an already-active version; a draft version is rejected.

    Args:
        template_id: Template ID, value code (e.g., 'PERSON'), or synonym.
        version: The inactive version to restore to active.
        namespace: Namespace scope.
    """
    try:
        data = await get_client().reactivate_template(
            template_id=template_id, version=version, namespace=namespace,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def add_edge_type_endpoints(
    template_id: str,
    add_source_templates: list[str] | None = None,
    add_target_templates: list[str] | None = None,
    namespace: str | None = None,
) -> str:
    """Additively widen an edge type's allowed endpoint set — add new source
    and/or target templates to an existing relationship template (PoNIF #7)
    WITHOUT the delete+recreate that would strand its existing edges.

    Endpoints are **append-only**: this only ADDS allowed endpoint templates,
    never removes (removal is the edge-stranding direction). The change is
    applied in place (no new version), preserves every existing edge, is
    idempotent, and each new endpoint must be a real template. No reindex or
    reporting migration is needed — the relationship indexes and reporting
    columns are generic.

    Use this instead of recreating an edge type when you need a new doc type to
    participate in an existing relationship (e.g. add a new template to the
    allowed targets of a generic citation edge).

    Args:
        template_id: The edge type — template ID, value code, or synonym.
        add_source_templates: Template values/IDs to add to the allowed sources.
        add_target_templates: Template values/IDs to add to the allowed targets.
        namespace: Namespace scope.
    """
    try:
        data = await get_client().add_edge_type_endpoints(
            template_id=template_id,
            add_source_templates=add_source_templates,
            add_target_templates=add_target_templates,
            namespace=namespace,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def get_template_dependencies(template_id: str, namespace: str | None = None) -> str:
    """Show what depends on a template: child templates and documents.

    The counts cover every namespace only for a caller who may deactivate the
    template (write on its namespace); anyone else sees dependents in the
    namespaces they can read. counts_scope says which ('all' or 'readable').
    child_templates names at most 10 children, and only ones in namespaces you
    can read, so child_template_count can exceed the names either way: past 10,
    and under 'all' through children in namespaces you cannot read.

    Args:
        template_id: Template ID, value code (e.g., 'PERSON'), or synonym.
    """
    try:
        data = await get_client().get_template_dependencies(template_id, namespace=namespace)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def get_template_versions(
    template_value: str | None = None,
    template_id: str | None = None,
    namespace: str | None = None,
) -> str:
    """List all versions of a template.

    Provide either template_value or template_id. Returns all versions
    sorted by version number descending.

    Args:
        template_value: Template value code (e.g., 'PATIENT').
        template_id: Template ID, value code (e.g., 'PERSON'), or synonym.
        namespace: Namespace to search in (only used with template_value). Omit for WIP_MCP_DEFAULT_NAMESPACE when set, else every namespace the key can read.
    """
    try:
        client = get_client()
        if template_value:
            data = await client.get_template_versions_by_value(template_value, namespace=namespace)
        elif template_id:
            data = await client.get_template_versions(template_id)
        else:
            return "Error: Provide either template_value or template_id."
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def validate_template(template_id: str, namespace: str | None = None) -> str:
    """Validate a template against the checks activation applies.

    Its references (parent, nested templates, terminologies, document
    reference targets, an edge type's endpoints) must exist, be active and be
    readable by the caller; pinned versions must exist; reference fields must
    declare what they reference. A draft is checked together with the drafts
    it would activate alongside it (will_also_activate).

    Args:
        template_id: Template ID, value code (e.g., 'PERSON'), or synonym.
    """
    try:
        data = await get_client().validate_template(template_id, namespace=namespace)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


# ===================================================================
# Tools — Documents
# ===================================================================


@mcp.tool()
async def list_documents(
    template_value: str | None = None,
    namespace: str | None = None,
    template_id: str | None = None,
    status: str | None = None,
    latest_only: bool = True,
    page: int = 1,
    page_size: int = 20,
) -> str:
    """List documents, optionally filtered by template.

    Args:
        template_value: Filter by template value code (e.g., 'PATIENT'). Most convenient filter.
        template_id: Filter by template ID, value code (e.g., 'PERSON'), or synonym.
        namespace: Filter by namespace.
        status: Filter by status ('active' or 'inactive'). With latest_only it
            applies to each document's latest version: 'inactive' lists
            soft-deleted documents, not superseded versions.
        latest_only: Only return the latest version of each document.
    """
    try:
        data = await get_client().list_documents(
            namespace=namespace,
            template_id=template_id,
            template_value=template_value,
            status=status,
            latest_only=latest_only,
            page=page,
            page_size=page_size,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def get_template_facets(
    namespace: str | None = None, status: str = "active"
) -> str:
    """Which templates are this namespace's documents instances of?

    Grouped from the documents themselves, not from template ownership: a
    document's namespace is independent of its template's namespace, so
    list_templates(namespace=X) — the templates X owns — cannot answer this.
    A namespace whose documents sit on shared or foreign templates would
    look empty there; these facets reach every template the documents
    actually use. Use this to build template pickers or namespace overviews.

    Each facet carries template_id, template_value, the template's OWN
    namespace (may differ from the queried one), and document_count —
    distinct logical documents, version rows collapse before counting.

    Args:
        namespace: Namespace to facet. Omittable when the key reads only one
            namespace, or its scope implies one; administrators name it.
        status: Count documents in this status — 'active' (default),
            'inactive', or 'all' to disable the filter.
    """
    try:
        data = await get_client().get_template_facets(
            namespace=namespace, status=status
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def get_document(document_id: str, version: int | None = None) -> str:
    """Get a document by ID.

    Args:
        document_id: Document ID.
        version: Specific version. None = latest.
    """
    try:
        data = await get_client().get_document(
            document_id=document_id, version=version
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def validate_document(
    template_id: str, data: dict, namespace: str | None = None
) -> str:
    """Validate document data against a template without saving.

    Use this for pre-validation before submission, testing data against templates,
    or computing an identity hash without creating a document.

    Args:
        template_id: Template ID, value code (e.g., 'PERSON'), or synonym.
        data: The field values to validate (a dict matching the template's fields).
        namespace: Namespace scope.

    Returns validation result with: valid (bool), errors (list), warnings (list),
    identity_hash (if valid), and template_version used.
    """
    try:
        data = await get_client().validate_document(
            template_id=template_id, data=data, namespace=namespace
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def validate_documents(
    template_id: str,
    items: list[dict],
    namespace: str | None = None,
    template_version: int | None = None,
) -> str:
    """Validate multiple documents against ONE template without saving.

    Bulk, side-effect-free counterpart to validate_document — validate a whole
    dataset as a dry run in a single call instead of one request per row. All
    items validate against the same template; no documents, versions, or
    identity-hash registrations are created.

    Args:
        template_id: Template ID, value code (e.g., 'PERSON'), or synonym. One template for the whole batch.
        items: List of field-value dicts, each matching the template's fields (like validate_document's `data`).
        namespace: Namespace scope (applies to every item).
        template_version: Specific template version. None = latest.

    Returns {"results": [...]} — one validation result per input item, in the
    same order, each with: valid (bool), errors (list), warnings (list),
    identity_hash (if valid), template_version. A document being invalid is
    reported via that item's valid=false + errors. An unresolvable template_id
    fails the whole call (404), since the batch is single-template.
    """
    try:
        data = await get_client().validate_documents(
            template_id=template_id,
            items=items,
            namespace=namespace,
            template_version=template_version,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def validate_template_candidate(
    template_definition: dict,
    namespace: str | None = None,
    documents: list[dict] | None = None,
    sample_template: str | None = None,
    sample_limit: int = 100,
) -> str:
    """Test a DRAFT template definition against real documents BEFORE creating it.

    The what-if half of schema evolution: create_template is an upsert, so
    every same-name create mints a real version (which also materializes a
    per-version reporting table). Iterate on a schema change HERE instead —
    the candidate is never persisted, cached, or registered; nothing exists
    after the call. When the candidate validates cleanly, create it for real
    with create_template and read the impact block in that response.

    Declared renames are honored: a candidate carrying
    renames {new_field: old_field} validates sampled documents as-if
    re-keyed (the same semantics an applied migration uses), so a rename
    does not false-fail as unknown_field + missing mandatory.

    Args:
        template_definition: The candidate definition, same shape as a
            create_template payload (fields, identity_fields, rules,
            renames, ...). Reference values should be canonical IDs or
            resolvable synonyms — an unresolvable reference surfaces as a
            per-document validation error, as on a real write.
        namespace: Namespace context for term/reference resolution.
        documents: Explicit data payloads to validate. Mutually exclusive
            with sample_template — provide exactly one.
        sample_template: Template ID, value, or synonym — validates the most
            recently updated ACTIVE documents of that template against the
            candidate ("would my last N docs validate against this draft?").
        sample_limit: Sample size (default 100, max 500).

    Returns {total, valid_count, invalid_count, results: [...]} — per
    document: index, document_id (None for explicit payloads), and the full
    validation result with errors.
    """
    try:
        data = await get_client().validate_template_candidate(
            template_definition=template_definition,
            namespace=namespace,
            documents=documents,
            sample_template=sample_template,
            sample_limit=sample_limit,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def create_document(document: dict, namespace: str | None = None) -> str:
    """Create a document (an instance of a template).

    Args:
        document: Document data. Required:
            - template_id: Template ID, value code (e.g., 'PERSON'), or synonym.
            - template_version: Pin to a specific template version. Recommended —
              without it, WIP resolves "latest active" which may not be what you
              expect if multiple versions are active. See wip://conventions.
            - data: The field values (a dict matching the template's fields).
        namespace: Namespace. Omit to use document's namespace field or server default.

    Term fields: Submit the human-readable value (e.g., "United Kingdom").
    WIP resolves it to the term_id automatically. If resolution fails,
    you'll get a clear error indicating which field/value failed.

    Identity: If the template defines identity_fields and this document
    matches an existing one, it creates a new version instead of a duplicate.
    Do not include timestamps or per-run data in document fields — it breaks
    dedup or causes unnecessary version churn. See wip://conventions.

    Example:
        create_document({
            "template_id": "TPL-xxx",
            "template_version": 1,
            "namespace": "wip",
            "data": {
                "name": "Jane Doe",
                "email": "jane@example.com",
                "gender": "Female"
            }
        })
    """
    try:
        client = get_client()
        _place_in_namespace([document], namespace, client.default_namespace)
        data = await client.create_document(document)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def create_documents_bulk(documents: list[dict], namespace: str | None = None) -> str:
    """Create multiple documents at once. Returns per-item results.

    Each item has the same shape as create_document's document.

    Args:
        documents: List of document data dicts.
        namespace: Namespace for all documents. Omit to use per-document namespace or server default.
    """
    try:
        client = get_client()
        _place_in_namespace(documents, namespace, client.default_namespace)
        data = await client.create_documents(documents)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def query_documents(filters: dict) -> str:
    """Query documents with complex filters (low-level). Prefer query_by_template for easier use.

    Args:
        filters: Query body with these fields:
            - template_id: Template ID, value code (e.g., 'PERSON'), or synonym (required for field filters).
            - namespace: Filter by namespace.
            - status: Filter by status ('active', 'inactive').
            - page, page_size: Pagination.
            - filters: List of {field, operator, value} objects.
              Field names must include 'data.' prefix (e.g., 'data.country').
              Operators: eq, ne, gt, gte, lt, lte, in, nin, exists, regex.
              Example: [{"field": "data.country", "operator": "eq", "value": "CH"}]
    """
    try:
        data = await get_client().query_documents(filters)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def get_document_relationships(
    document_id: str,
    direction: str = "both",
    template: str | None = None,
    namespace: str | None = None,
    active_only: bool = True,
    page: int = 1,
    page_size: int = 50,
    include: str | None = None,
) -> str:
    """List relationship documents touching a document.

    Returns relationship documents (templates declared with usage='relationship')
    that point at (incoming) or from (outgoing) the given document. The
    Mongo collection is indexed on data.source_ref / data.target_ref so
    these queries are O(matches), not O(documents).

    Args:
        document_id: Seed document ID (or any synonym/value the Registry resolves).
        direction: 'incoming', 'outgoing', or 'both' (default 'both').
        template: Comma-separated edge type values to include
            (default: all edge types).
        namespace: List only edges stored in this namespace. Default:
            WIP_MCP_DEFAULT_NAMESPACE when set, else every namespace you can
            read — an edge lives in its source's namespace, so a document's
            incoming edges may sit in other namespaces.
        active_only: Exclude inactive rel docs (default True).
        page, page_size: Pagination (default 1 / 50, page_size max 500).
        include: 'peers' embeds a compact projection of the document at the
            other end of each edge (saves a get_document per row). A peer in
            a namespace you cannot read reports peer_error_code 'not_found'.

    Example:
        # All experiments referencing a molecule:
        get_document_relationships(molecule_id, direction="incoming",
                                   template="EXPERIMENT_INPUT")
    """
    try:
        data = await get_client().get_document_relationships(
            document_id=document_id,
            direction=direction,
            template=template,
            namespace=namespace,
            active_only=active_only,
            include=include,
            page=page,
            page_size=page_size,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def traverse_documents(
    document_id: str,
    depth: int = 1,
    types: str | None = None,
    direction: str = "outgoing",
    namespace: str | None = None,
) -> str:
    """N-hop graph traversal from a document via relationship documents.

    BFS expansion through edge types. At each hop, follows
    rel docs touching the current frontier and adds the *other* endpoint
    document_ids to the next frontier. Visited docs are skipped (cycles
    terminate). Capped at depth=10 and max 1000 nodes — sets
    truncated=true when reachable nodes were left unread (the node cap, or
    endpoints you cannot read crowding a hop); reaching depth does not.

    Returns a flat list of nodes with depth, path (chain of doc_ids
    from seed exclusive to node inclusive), and via_relationship (the
    rel doc traversed to reach each node). Edges are implicit; call
    get_document_relationships on individual nodes for explicit edge data.

    Args:
        document_id: Seed document ID (or any resolvable identifier).
        depth: Number of relationship hops, 1..10 (default 1).
        types: Comma-separated edge type values to constrain the
            traversal (default: all edge types).
        direction: 'outgoing', 'incoming', or 'both' (default 'outgoing').
        namespace: Walk only this namespace. Default: WIP_MCP_DEFAULT_NAMESPACE
            when set, else every namespace you can
            read; the walk stops at (and does not return) a document in a
            namespace you cannot read.

    Example:
        # Two-hop lineage of an experiment, only via EXPERIMENT_INPUT edges:
        traverse_documents(exp_id, depth=2, direction="outgoing",
                          types="EXPERIMENT_INPUT")
    """
    try:
        data = await get_client().traverse_documents(
            document_id=document_id,
            depth=depth,
            types=types,
            direction=direction,
            namespace=namespace,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def get_document_versions(document_id: str) -> str:
    """List all versions of a document.

    Returns all versions with the latest version number and total count.

    Args:
        document_id: Document ID (e.g., 'DOC-xxx').
    """
    try:
        data = await get_client().get_document_versions(document_id)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def update_document(
    document_id: str,
    patch: dict,
    if_match: int | None = None,
    metadata_patch: dict | None = None,
) -> str:
    """Apply a partial update to a document via RFC 7396 JSON Merge Patch.

    Creates a new version (N+1) of the document. The previous version becomes
    inactive. NATS DOCUMENT_UPDATED is published — same event reporting-sync
    consumes for new versions, so the reporting layer refreshes automatically.

    Metadata versions like data: a change to `metadata.custom` (via
    `metadata_patch`) creates a new version exactly like a `data` change.
    Metadata never feeds the identity hash — it cannot create or dedup a
    document — but it is document content, not a mutable side-channel.

    Args:
        document_id: Document ID (e.g. 'DOC-xxx') or registered synonym.
        patch: JSON Merge Patch applied to the document's `data` field.
            - Objects are deep-merged
            - Arrays are REPLACED entirely (not merged element-wise)
            - `null` values DELETE the corresponding key
            Pass {} for a metadata-only update.
        if_match: Optional optimistic concurrency control: the document's
            `revision` as last read (equal to its version, except on a
            versioned:false template). If supplied, the patch fails with
            `concurrency_conflict` unless the document still holds it.
        metadata_patch: Optional JSON Merge Patch applied to the document's
            `metadata.custom` (same RFC 7396 semantics as `patch`).
            Platform-owned metadata (warnings, source_system) cannot be
            addressed. Omitted = metadata carries forward unchanged.

    Restrictions:
        - Cannot change identity fields (use create_document to create a new
          document instead — error code `identity_field_change`).
        - Returns `append_only` if the document's template declares no
          `identity_fields`: identity-less templates are append-only
          (create-only) — create a new document instead of patching.
        - Soft-deleted / non-existent documents return `not_found`; re-post a
          deleted document's full data to bring it back.
        - The merged document must still validate against the template the
          document was originally created with (PATCH does NOT migrate to a
          newer template version).

    Example — update one field:
        update_document("DOC-123", {"score": 92})

    Example — delete an optional field via null:
        update_document("DOC-123", {"middle_name": None})

    Example — concurrency-safe update:
        update_document("DOC-123", {"status": "approved"}, if_match=4)

    Example — metadata-only update (mints a new version):
        update_document("DOC-123", {}, metadata_patch={"source_tag": "batch-7"})
    """
    try:
        data = await get_client().update_document(
            document_id, patch, if_match=if_match,
            metadata_patch=metadata_patch,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def migrate_documents(
    template_id: str,
    from_version: int,
    to_version: int,
    dry_run: bool = True,
    namespace: str | None = None,
) -> str:
    """Migrate a cohort of documents from one template version to another.

    The "move" half of the template-version lifecycle: re-pins every active
    document currently on `from_version` to `to_version`. Each document's
    existing data is re-validated against the TARGET version (which must be
    active; the source may be inactive/frozen). On apply a new document version
    is created — or the single version overwritten in place for `versioned:
    false` templates — keeping the same document_id and identity_hash. No data
    transformation happens here.

    ALWAYS dry-run first (the default). A dry-run returns a per-document
    readiness report without writing anything; `failed == 0` guarantees a
    successful apply (barring concurrent writes). Documents that fail surface
    `validation_failed` with the field errors — e.g. a field removed in the new
    version is still present (`unknown_field`), or a newly-mandatory field is
    missing (`required`). Fix those (e.g. PATCH-null a removed field via
    update_document) while the source version is still writable, then re-run.
    A document can also fail with `identity_hash_stale`: its stored identity
    hash is not the one its identity produces under the target version. PATCH
    does not fix that; re-hash the namespace (POST
    /api/document-store/maintenance/rehash-identities) if the hash predates the
    current identity rules, or create new documents if the target changes what
    identifies them.

    The migration is IDENTITY-PRESERVING only: the two template versions must
    declare the same identity_fields. If they differ the re-pin would change the
    identity hash — that is a fork (create new documents under the new template),
    not a migrate, and the whole operation is rejected (`identity_fields_changed`).

    Args:
        template_id: Template to migrate (canonical UUID or registered value/synonym).
        from_version: Source template version the documents are currently pinned to.
            May be inactive (frozen) — migration validates against the target.
        to_version: Target template version. Must be active.
        dry_run: When true (default), report readiness without writing.
        namespace: Cohort namespace. Omittable when the key reads only one namespace,
            or its scope implies one; administrators name it.

    Returns the migrate envelope: dry_run, from/to_version, total, succeeded,
    failed, and per-document `results`.

    Example — readiness check, then apply:
        migrate_documents("WIDGET", from_version=1, to_version=2)            # dry-run
        migrate_documents("WIDGET", from_version=1, to_version=2, dry_run=False)
    """
    try:
        data = await get_client().migrate_documents(
            template_id, from_version, to_version,
            dry_run=dry_run, namespace=namespace,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e, check=(
            f"run migrate_documents again with dry_run=true: documents already moved "
            f"to version {to_version} are no longer in the version {from_version} cohort."
        ))


@mcp.tool()
async def delete_document(
    document_id: str,
    hard_delete: bool = False,
    version: int | None = None,
    force: bool = False,
) -> str:
    """Delete a document. Soft-delete (deactivate) by default.
    Set hard_delete=true to permanently remove (requires namespace deletion_mode='full').
    A hard delete is refused (error_code invalid_state, details.rule "referenced")
    while other documents still reference the document; details.referrers lists
    them per namespace and template.

    Args:
        document_id: Document ID to delete.
        hard_delete: Permanently remove (requires namespace deletion_mode='full').
        version: Specific version to hard-delete (default: all versions). Ignored for soft-delete.
            Deleting one of several versions is refused only by pinned references to it.
        force: With hard_delete, delete even while referenced; those references stop
            resolving and are reported in details.broken_references.
    """
    try:
        data = await get_client().delete_document(
            document_id, hard_delete=hard_delete, version=version, force=force,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def delete_documents_bulk(
    document_ids: list[str],
    hard_delete: bool = False,
    namespace: str | None = None,
    force: bool = False,
) -> str:
    """Delete multiple documents at once. Returns per-item results.

    Prefer this over repeated delete_document calls when clearing many
    documents (e.g., before a re-import). Soft-delete (deactivate) by default.
    A hard delete of a document other documents still reference is refused per
    item (error_code invalid_state, details.rule "referenced"); referrers listed
    in the same call do not count, so a document and its edges can go together.

    Args:
        document_ids: Document IDs or synonyms to delete.
        hard_delete: Permanently remove all listed documents (requires namespace
            deletion_mode='full'). Applies uniformly to every id.
        namespace: Namespace for synonym resolution. Omit to use the server default.
        force: With hard_delete, delete even while referenced; those references
            stop resolving and are reported in details.broken_references.
    """
    try:
        items = [{"id": did, "hard_delete": hard_delete} for did in document_ids]
        if force:
            items = [{**item, "force": True} for item in items]
        data = await get_client().delete_documents(items, namespace=namespace)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


# ===================================================================
# Tools — Import/Export
# ===================================================================


@mcp.tool()
async def export_terminology(
    terminology_id: str,
    format: str = "json",
    include_relations: bool = True,
    namespace: str | None = None,
    include_inactive: bool = False,
    include_metadata: bool = True,
    languages: list[str] | None = None,
) -> str:
    """Export a terminology with its terms (and optionally relations).

    By default only active terms are exported. To move a terminology whole,
    with its lifecycle, pass format='json' and include_inactive=true:
    deprecated terms then carry their reason and replacement, inactive
    terms are included, and import_terminology recreates both. A CSV export
    carries only each term's value, label, description, sort order, status,
    names (a JSON list) and metadata: no parent, deprecation reason,
    replacement or relations.

    Args:
        terminology_id: Terminology ID, value code (e.g., 'COUNTRY'), or synonym.
        format: 'json' (the format import_terminology takes) or 'csv' (a
            flat term list).
        include_relations: Include ontology relations in export.
        namespace: Namespace the terminology identifier resolves in.
        include_inactive: Also export deprecated and inactive terms, and
            inactive relations (default false).
        include_metadata: Include terms' and the terminology's metadata
            (default true).
        languages: Keep only names in these languages (ISO 639-1 codes) and
            names without a language; omit for every language.
    """
    try:
        data = await get_client().export_terminology(
            terminology_id=terminology_id,
            format=format,
            include_relations=include_relations,
            namespace=namespace,
            include_inactive=include_inactive,
            include_metadata=include_metadata,
            languages=languages,
        )
        if isinstance(data, str):
            return data
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def import_terminology(
    data: dict | list,
    format: str = "json",
    skip_duplicates: bool = True,
    update_existing: bool = False,
    namespace: str | None = None,
) -> str:
    """Import a terminology with terms from JSON data or CSV text.

    The JSON format is the one export_terminology produces. For CSV, pass
    format='csv' and data={"terminology_value": ..., "terminology_label": ...,
    "csv_content": "<the CSV text>"}; its columns are value, label,
    description, sort_order, status, metadata, names (a JSON list of names,
    as a JSON export carries them). A CSV with other headers adds
    "column_mapping": {csv_column: term_field}, e.g.
    {"Code": "value", "Name": "label"}.

    Import is extend-only: an existing term is never changed.

    Args:
        data: The terminology data to import (JSON, or the CSV object above).
        format: Import format: 'json' or 'csv'.
        skip_duplicates: Report a term that already exists as skipped
            instead of as an error.
        update_existing: Same effect as skip_duplicates (an existing term is
            left unchanged and reported as skipped).
        namespace: Target namespace. Omit to use server default.
    """
    try:
        result = await get_client().import_terminology(
            data=data,
            format=format,
            skip_duplicates=skip_duplicates,
            update_existing=update_existing,
            namespace=namespace,
        )
        return json.dumps(result, indent=2, default=str)
    except Exception as e:
        return _error(e)


# ===================================================================
# Tools — Table View (Denormalized Export)
# ===================================================================


@mcp.tool()
async def get_table_view(
    template_value: str,
    status: str | None = None,
    page: int = 1,
    page_size: int = 100,
    namespace: str | None = None,
) -> str:
    """Get a flattened, spreadsheet-like view of documents for a template.

    Arrays are cross-product expanded into rows; a document whose arrays
    would expand past 1000 rows keeps them as JSON cells instead. One
    response carries at most 10,000 flattened rows — a larger page is
    refused (422); lower page_size.
    Returns columns with type info and denormalized rows — ideal for
    data analysis and review.

    Args:
        template_value: Template value code (e.g., 'PATIENT').
        status: Filter by status (default: active).
        page: Page number (default: 1).
        page_size: Rows per page (default: 100, max: 1000).
        namespace: Namespace the template value is resolved in and the
            documents are limited to. Omit for WIP_MCP_DEFAULT_NAMESPACE when
            set, else the documents of every namespace the caller can read.

    Needs read on the namespace the template lives in: the template's
    layout is shown only to its namespace's readers, so a template the caller
    cannot read answers not found at the template lookup, even when the
    caller can read documents on it elsewhere. Read those with
    list_documents(template_value=...), which filters on the value the
    documents carry and never reads the template; get_template_facets shows
    which templates a namespace's documents use.
    """
    try:
        tmpl = await get_client().get_template_by_value(
            value=template_value, namespace=namespace
        )
        template_id = tmpl.get("template_id")
        if not template_id:
            raise ValueError(f"template '{template_value}' has no template_id")
        data = await get_client().get_table_view(
            template_id=template_id, status=status, page=page, page_size=page_size,
            namespace=namespace,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


CSV_PREVIEW_ROWS = 100


def _truncate_csv(csv_content: str, max_rows: int) -> str:
    """The header and at most max_rows records, cut at a record boundary.

    Counts records, not lines: a quoted cell may hold line breaks, so a
    line count both mislabels a complete export as truncated and can cut
    through a record.
    """
    import csv
    import io

    rows = list(csv.reader(io.StringIO(csv_content, newline="")))
    records = len(rows) - 1 if rows else 0
    if records <= max_rows:
        return csv_content
    out = io.StringIO()
    csv.writer(out, lineterminator="\r\n").writerows(rows[: max_rows + 1])
    return out.getvalue() + f"\n... truncated: first {max_rows} of {records} rows"


@mcp.tool()
async def export_table_csv(
    template_value: str,
    status: str | None = None,
    include_metadata: bool = True,
    namespace: str | None = None,
) -> str:
    """Export documents for a template as CSV.

    Returns the raw CSV content. Useful for data export, sharing, or
    importing into spreadsheets or other tools.

    Args:
        template_value: Template value code (e.g., 'PATIENT').
        status: Filter by status (default: active).
        include_metadata: Include document_id, version, timestamps (default: true).
        namespace: Namespace the template value is resolved in and the
            documents are limited to. Omit for WIP_MCP_DEFAULT_NAMESPACE when
            set, else the documents of every namespace the caller can read.

    At most 100 rows are returned; a longer export ends with a line saying
    how many rows it has.

    Needs read on the namespace the template lives in: the template's
    layout is shown only to its namespace's readers, so a template the caller
    cannot read answers not found at the template lookup, even when the
    caller can read documents on it elsewhere. Read those with
    list_documents(template_value=...), which filters on the value the
    documents carry and never reads the template; get_template_facets shows
    which templates a namespace's documents use.
    """
    try:
        tmpl = await get_client().get_template_by_value(
            value=template_value, namespace=namespace
        )
        template_id = tmpl.get("template_id")
        if not template_id:
            raise ValueError(f"template '{template_value}' has no template_id")
        csv_content = await get_client().export_table_csv(
            template_id=template_id, status=status, include_metadata=include_metadata,
            namespace=namespace,
        )
        return _truncate_csv(csv_content, CSV_PREVIEW_ROWS)
    except Exception as e:
        return _error(e)


# ===================================================================
# Tools — Search & Reporting
# ===================================================================


@mcp.tool()
async def search(
    query: str,
    types: list[str] | None = None,
    namespace: str | None = None,
    page: int = 1,
    page_size: int = 20,
    template: str | None = None,
    mode: str = "auto",
    include_inactive: bool = False,
    snippet_format: str = "html",
) -> str:
    """Unified search across all WIP entities (via reporting-sync).

    For documents, the search uses PostgreSQL full-text indexing on
    template fields that declared `full_text_indexed: true` at template
    creation. Tables without indexed fields fall back to substring
    matching. The default `mode='auto'` does the right thing per
    table — apps don't have to think about it.

    The response groups hits per entity type, each with its own
    pagination envelope. See `wip://conventions` for the
    platform pagination contract; each type has `items`, `total`,
    `page`, `page_size`, `pages`. Same `page`/`page_size` applies to
    every type.

    Args:
        query: Search string. For full-text mode, this is parsed by
            plainto_tsquery (whitespace-tokenised AND query). For
            substring mode, it's an ILIKE pattern (no wildcards needed).
        types: Filter by entity type: 'terminology', 'term', 'template',
            'document', 'file'. Omit to search all types.
        namespace: Filter by namespace. Omit for WIP_MCP_DEFAULT_NAMESPACE when set, else every namespace the key can read.
        page: Page number (1-indexed). Default 1.
        page_size: Items per type. Default 20, cap 100.
        template: Restrict document search to a single template (by
            value, e.g. 'LESSON'). Other entity-type searches ignore
            this filter.
        mode: Document-search strategy.
            - 'auto' (default): use FTS where available, substring
              elsewhere. Picks the right path per table.
            - 'fts': force FTS — tables without indexed fields are
              skipped. Use when ranking is required.
            - 'substring': legacy ILIKE across text columns. Works on
              every doc_* table regardless of indexing; no ranking.
        include_inactive: When false (default), only active documents
            are returned (PoNIF #1: inactive means retired). Set true
            to surface deleted docs in deliberate queries.
        snippet_format: Snippet rendering for FTS hits.
            - 'html' (default): wraps matched terms with <b>...</b>.
            - 'text': plain text without highlighting markup.

    FTS document hits carry `score` (ts_rank float) and `snippet`
    (ts_headline excerpt). Substring hits and non-document results
    have neither. Within each type bucket FTS hits sort by score
    descending, then substring hits, then by relevance heuristics.
    """
    try:
        data = await get_client().unified_search(
            query=query,
            types=types,
            namespace=namespace,
            page=page,
            page_size=page_size,
            template=template,
            mode=mode,
            include_inactive=include_inactive,
            snippet_format=snippet_format,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def search_registry(
    query: str,
    namespace: str | None = None,
    entity_type: str | None = None,
) -> str:
    """Search the Registry for entries by ID or composite key.

    Args:
        query: Search string (matches entry IDs and composite key values).
        namespace: Filter by namespace.
        entity_type: Filter by type: 'terminologies', 'terms', 'templates', 'documents'.
    """
    try:
        data = await get_client().search_registry(
            query=query, namespace=namespace, entity_type=entity_type
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


# ===================================================================
# Tools — Files
# ===================================================================


@mcp.tool()
async def list_files(
    namespace: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> str:
    """List files stored in WIP (binary file storage via the object store)."""
    try:
        data = await get_client().list_files(
            namespace=namespace, page=page, page_size=page_size
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def get_file_metadata(file_id: str) -> str:
    """Get metadata for a file (not the file content itself)."""
    try:
        data = await get_client().get_file(file_id)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


# The Office Open XML types by extension. Python's own table lacks them and
# reads them from the system's mime.types, which a slim image does not have:
# the guess fell back to application/octet-stream, which a file field
# allowing only Office types refuses.
_OOXML_TYPES = {
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".dotx": "application/vnd.openxmlformats-officedocument.wordprocessingml.template",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xltx": "application/vnd.openxmlformats-officedocument.spreadsheetml.template",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".potx": "application/vnd.openxmlformats-officedocument.presentationml.template",
    ".ppsx": "application/vnd.openxmlformats-officedocument.presentationml.slideshow",
}


def _upload_content_type(filename: str) -> str:
    """The content type upload_file declares for a file: by its extension,
    application/octet-stream when that names none."""
    import mimetypes

    ooxml = _OOXML_TYPES.get(Path(filename).suffix.lower())
    return ooxml or mimetypes.guess_type(filename)[0] or "application/octet-stream"


@mcp.tool()
async def upload_file(
    file_path: str,
    namespace: str | None = None,
    description: str | None = None,
    tags: str | None = None,
    category: str | None = None,
) -> str:
    """Upload a file to WIP from a local path. Returns file_id and metadata.

    Use the returned file_id as the value of a document's file field.

    Args:
        file_path: Absolute path to the file on the local machine.
        namespace: Namespace to store the file in. Uses WIP_MCP_DEFAULT_NAMESPACE if omitted.
        description: Optional description of the file.
        tags: Optional comma-separated tags (e.g., 'receipt,2024,tax').
        category: Optional category (e.g., 'receipt', 'manual', 'report').
    """
    try:
        client = get_client()
        namespace = client._ns(namespace)
        p = Path(file_path)
        if not p.exists():
            return f"Error: File not found: {file_path}"
        if not p.is_file():
            return f"Error: Not a file: {file_path}"

        content = p.read_bytes()
        content_type = _upload_content_type(p.name)
        tag_list = [t.strip() for t in tags.split(",")] if tags else None

        data = await client.upload_file(
            file_content=content,
            filename=p.name,
            content_type=content_type,
            namespace=namespace,
            description=description,
            tags=tag_list,
            category=category,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def delete_file(file_id: str, force: bool = False) -> str:
    """Soft-delete a file (sets status to inactive).

    Blocked if documents reference the file unless force=true.

    Args:
        file_id: File ID to delete.
        force: Force deletion even if referenced by documents.
    """
    try:
        data = await get_client().delete_file(file_id, force=force)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def reactivate_file(file_id: str) -> str:
    """Bring a soft-deleted file back into service under the same file_id.

    A soft-deleted file is retired, not gone: its record and bytes are kept.
    It comes back as status "orphan", or "active" when documents still
    reference it. Result status is "reactivated", or "unchanged" for a file
    that was not deleted. Refused (error_code invalid_state, rule
    storage_missing) when the object store no longer holds the bytes —
    upload the same bytes again instead: an upload of a soft-deleted file's
    bytes revives it too.

    Args:
        file_id: File ID (or synonym) of the soft-deleted file.
    """
    try:
        data = await get_client().reactivate_file(file_id)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def hard_delete_file(file_id: str) -> str:
    """Permanently delete a file from object storage.

    The file must already be soft-deleted (inactive). This is irreversible
    and reclaims storage. Use delete_file first, then hard_delete_file.
    Refused while a document still references the file (the documents are
    named), and when the object store refuses to delete the bytes: the file
    then stays recorded, inactive, and is not deleted.

    Args:
        file_id: File ID to permanently remove.
    """
    try:
        data = await get_client().hard_delete_file(file_id)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def get_file_documents(file_id: str) -> str:
    """Find which documents reference a file.

    Returns document IDs, template info, and the field path where
    the file is referenced.

    Args:
        file_id: File ID to check references for.
    """
    try:
        data = await get_client().get_file_documents(file_id)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


# ===================================================================
# Tools — Template-Aware Query
# ===================================================================


@mcp.tool()
async def get_template_fields(
    template_value: str,
    namespace: str | None = None,
    portable: bool = False,
) -> str:
    """Get a clean summary of a template's fields — name, type, mandatory, references.

    Use this to understand what fields a template has before querying or creating
    documents. Returns the template_id so you can use it directly in queries.

    Args:
        template_value: Template value code (e.g., 'PATIENT', 'BANK_TRANSACTION').
        namespace: Optional namespace filter.
        portable: If true, references (terminology_ref, template_ref) are
            returned as portable value names instead of this instance's
            UUIDs — required when writing seed files.
    """
    try:
        tmpl = await get_client().get_template_by_value(
            value=template_value, namespace=namespace, portable=portable
        )
        fields = tmpl.get("fields", [])
        summary = {
            "template_id": tmpl.get("template_id"),
            "template_value": tmpl.get("value"),
            "version": tmpl.get("version"),
            "namespace": tmpl.get("namespace"),
            "identity_fields": tmpl.get("identity_fields", []),
            "fields": [
                {
                    "name": f["name"],
                    "type": f.get("type", "string"),
                    "mandatory": f.get("mandatory", False),
                    **({"terminology_ref": f["terminology_ref"]} if f.get("terminology_ref") else {}),
                    **({"template_ref": f["template_ref"]} if f.get("template_ref") else {}),
                    **({"semantic_type": f["semantic_type"]} if f.get("semantic_type") else {}),
                }
                for f in fields
            ],
        }
        return json.dumps(summary, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def query_by_template(
    template_value: str,
    field_filters: list[dict] | None = None,
    status: str | None = None,
    page: int = 1,
    page_size: int = 20,
    namespace: str | None = None,
) -> str:
    """Query documents by template value with easy field filtering.

    Resolves template_value to template_id automatically. Field names are
    auto-prefixed with 'data.' so you can write 'country' instead of 'data.country'.

    Args:
        template_value: Template value code (e.g., 'PATIENT').
        field_filters: List of filters. Each: {field, operator, value}.
            Field names are auto-prefixed with 'data.' if needed.
            Operators: eq, ne, gt, gte, lt, lte, in, nin, exists, regex.
            Example: [{"field": "country", "operator": "eq", "value": "CH"}]
        status: Filter by document status (default: active).
        namespace: Namespace filter.
    """
    try:
        # Resolve template_value → template_id
        tmpl = await get_client().get_template_by_value(
            value=template_value, namespace=namespace
        )
        template_id = tmpl.get("template_id")

        # Build query body
        query: dict = {
            "template_id": template_id,
            "page": page,
            "page_size": page_size,
        }
        if status:
            query["status"] = status
        if namespace:
            query["namespace"] = namespace

        # Build filters with auto-prefix
        if field_filters:
            filters = []
            for f in field_filters:
                field = f.get("field", "")
                # Auto-prefix with data. if not already prefixed
                if not field.startswith("data.") and field not in (
                    "document_id", "template_id", "namespace", "status",
                    "version", "created_at", "updated_at",
                ):
                    field = f"data.{field}"
                filters.append({
                    "field": field,
                    "operator": f.get("operator", "eq"),
                    "value": f.get("value"),
                })
            query["filters"] = filters

        data = await get_client().query_documents(query)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


# ===================================================================
# Tools — Reporting & SQL Query
# ===================================================================


@mcp.tool()
async def list_report_tables(table_name: str | None = None) -> str:
    """List reporting relations in PostgreSQL, grouped entity-first.

    One template ("entity") owns several relations: physical per-version
    tables doc_<value>__v<N> (one per template version, shaped by that
    version's own fields), the identity-core view doc_<value>__entities,
    and the bare-name view doc_<value> — the DEFAULT query surface. Both
    views carry only the columns shared by every version, so a field added
    in a later version is in its doc_<value>__v<N> table (and data_json) but
    not in the views, unless the template declares it in
    reporting.cross_version_view. Query
    the bare name unless you need one version's exact shape; the response's
    `entities` grouping lists every sibling version table so SQL never
    silently misses rows that live in another version's table.

    Args:
        table_name: If omitted, returns the entity grouping plus a compact
            flat summary of all relations (name, kind, row_count,
            column_count). If provided, returns full column detail (name,
            type, nullable) for that relation — works for views and version
            tables alike. Discover first, then inspect before writing SQL.
    """
    try:
        data = await get_client().list_report_tables(table_name=table_name)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def run_report_query(
    sql: str,
    params: list | None = None,
    max_rows: int = 1000,
    namespace: str | None = None,
) -> str:
    """Execute a read-only SQL query against the PostgreSQL reporting database.

    Use this for cross-template JOINs, aggregations, and analytics that
    aren't possible with the document query API.

    Args:
        sql: SQL SELECT query. Must be read-only (no INSERT/UPDATE/DELETE/DROP).
            Each namespace is its own PostgreSQL schema. The default query
            surface per template is the entity VIEW "<namespace>"."doc_<value>"
            (identity core + columns stable across template versions);
            physical rows live in per-version tables doc_<value>__v<N>, one
            per template version — query those directly only when you need a
            version's exact shape. Term fields have two columns: {field}
            (value) and {field}_term_id. Reference fields too: {field} (as
            submitted) and {field}_ref_id (the id it resolved to; join on
            it). Use list_report_tables() first to discover entities, their
            version tables, and columns.
        params: Optional list of parameter values for $1, $2, etc. placeholders.
        max_rows: Maximum rows to return (default 1000).
        namespace: When set, the query runs with the search_path pointed at that
            namespace's schema, so unqualified names like doc_patient resolve
            there. Omit and schema-qualify for cross-namespace queries —
            without namespace, an unqualified name fails with
            'relation does not exist' (the search_path is then public only).

    An admin or service key reads every namespace. Any other key reads only
    the namespaces it can read: a relation, view or function reaching another
    namespace fails with "permission denied". A named `namespace` the key
    cannot read answers not found. The query runs in a read-only transaction.

    Example:
        run_report_query("SELECT name, country FROM doc_patient WHERE country = $1",
                         ["CH"], namespace="clinic-a")
    """
    try:
        data = await get_client().run_report_query(
            sql=sql, params=params, max_rows=max_rows, namespace=namespace
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def export_report_csv(
    table: str | None = None,
    sql: str | None = None,
    params: list | None = None,
    namespace: str | None = None,
) -> str:
    """Export reporting data as CSV (streaming from PostgreSQL).

    Two modes:
    - Table mode: export an entire reporting table as CSV.
    - Query mode: export a SQL query result as CSV.

    Provide either `table` or `sql`, not both.

    Args:
        table: Table name to export (e.g., 'doc_patient', 'terminologies').
            Only doc_* tables and metadata tables are allowed. Requires
            `namespace`: each namespace is its own PostgreSQL schema.
        sql: SQL SELECT query. Must be read-only. Use for filtered/joined exports.
            Scoped like run_report_query: a namespace-scoped key reads only
            the namespaces it can read.
        params: Optional parameter values for $1, $2, etc. in the SQL query.
        namespace: The namespace whose schema holds the table (table mode,
            required). In query mode, sets the search_path so unqualified
            names like doc_patient resolve there; omit it and schema-qualify
            for cross-namespace queries.

    An invalid query, an unknown table or column, or a missing table is
    reported as an error, never as an empty CSV.

    Example:
        export_report_csv(table="doc_patient", namespace="clinic-a")
        export_report_csv(sql="SELECT name FROM doc_patient WHERE country = $1",
                          params=["CH"], namespace="clinic-a")
    """
    if not table and not sql:
        return "Error: provide either 'table' or 'sql'"
    if table and sql:
        return "Error: provide either 'table' or 'sql', not both"
    if table and not namespace:
        return "Error: table mode requires 'namespace' (the table lives in that namespace's schema)"
    try:
        csv_content = await get_client().export_report_csv(
            table=table, sql=sql, params=params, namespace=namespace
        )
        lines = csv_content.split("\n")
        if len(lines) > 102:
            return "\n".join(lines[:102]) + f"\n\n... truncated ({len(lines)} total lines)"
        return csv_content
    except Exception as e:
        return _error(e)


# ===================================================================
# Tools — Registered reporting views
# ===================================================================


@mcp.tool()
async def register_reporting_view(
    name: str,
    sql: str,
    namespace: str | None = None,
    registered_by: str | None = None,
) -> str:
    """Register a named SQL view in a namespace's reporting schema, or replace it.

    A registered view gives apps and agents a stable, named relation over the
    reporting tables (e.g. a hierarchy-aware search view), recreated after
    reporting rebuilds. Re-registering a name replaces the definition (the
    column set may change); the result's `created` is true only the first
    time, and `schema_qualified` is the view's full SQL name.

    Two rules that bite first:
    - Write the SQL the way you query it: unqualified names (doc_patient)
      resolve in the namespace's own schema. Schema-qualify only to reach
      another namespace.
    - Register only after the source templates have synced to reporting at
      least once. Bootstrap order: namespace → templates → first sync →
      views. Too early fails with 'relation "doc_x" does not exist'.

    Authorization: ADMIN on the namespace registers views that draw only on
    namespaces the key can read (anything else, including platform tables,
    is rolled back with 403); wip-admins / wip-services keys may register any
    view. Reading a view's rows takes read on every namespace it draws from.

    Args:
        name: View name (becomes "<namespace>"."<name>").
        sql: The SELECT statement the view wraps.
        namespace: Target namespace. Defaults to WIP_MCP_DEFAULT_NAMESPACE.
        registered_by: Optional audit label, e.g. "my-app-bootstrap". Defaults to
            the caller's identity (e.g. apikey:<name>); a replace without it
            records the replacing caller.

    Example:
        register_reporting_view("v_active_patients",
            "SELECT document_id, name FROM doc_patient WHERE status = 'active'",
            namespace="clinic-a", registered_by="clinic-bootstrap")
    """
    try:
        data = await get_client().register_reporting_view(
            name=name, sql=sql, namespace=namespace, registered_by=registered_by
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def list_reporting_views(namespace: str | None = None) -> str:
    """List a namespace's registered reporting views: name, SQL, and who
    registered them when. Requires READ on the namespace.

    Args:
        namespace: Namespace to list. Defaults to WIP_MCP_DEFAULT_NAMESPACE.
    """
    try:
        data = await get_client().list_reporting_views(namespace=namespace)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def read_reporting_view(
    name: str,
    namespace: str | None = None,
    filters: list[dict] | None = None,
    sort: list[dict] | None = None,
    limit: int | None = None,
    offset: int | None = None,
) -> str:
    """Read a registered view's rows with structured filters — no SQL.

    The read path for namespace-scoped keys: requires READ on the namespace
    and on every other namespace the view draws from; a view over platform
    tables reads only with an admin or service key. Only registered views are
    readable here; a view the caller may not read answers like an
    unregistered one.

    Args:
        name: The registered view's name.
        namespace: Namespace holding the view. Defaults to WIP_MCP_DEFAULT_NAMESPACE.
        filters: Predicates ANDed together, each {"column", "op", "value"}.
            op is one of eq, ne, lt, lte, gt, gte, like, ilike, in (value is a
            list), is_null, not_null (no value). Columns must be the view's
            own; an unknown column is a 400 naming the valid ones.
        sort: Each {"column", "direction": "asc" | "desc"}.
        limit: Rows per page, 1 to 1000 (server default 100).
        offset: Rows to skip (server default 0).

    Returns columns, rows (objects keyed by column), row_count and truncated.

    Example:
        read_reporting_view("v_active_patients", namespace="clinic-a",
            filters=[{"column": "name", "op": "ilike", "value": "%smith%"}],
            sort=[{"column": "name", "direction": "asc"}], limit=50)
    """
    try:
        data = await get_client().read_reporting_view(
            name=name, namespace=namespace, filters=filters, sort=sort,
            limit=limit, offset=offset,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def delete_reporting_view(name: str, namespace: str | None = None) -> str:
    """Drop a registered reporting view and its registration.

    Same authorization as registering (ADMIN on the namespace, or a
    wip-admins / wip-services key). Refused with 409 while another
    registered view depends on it — drop the dependent view first.

    Args:
        name: The registered view's name.
        namespace: Namespace holding the view. Defaults to WIP_MCP_DEFAULT_NAMESPACE.
    """
    try:
        data = await get_client().delete_reporting_view(name=name, namespace=namespace)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


# ===================================================================
# Tools — Import (CSV/XLSX)
# ===================================================================


# How long the import tool watches its job before handing the job id back to
# the agent. The host has a tool-call limit of its own (about five minutes), and
# the point of running the import as a job is that the answer outlives this
# call — so the watch ends short of the limit, with the id in hand, rather than
# at it with nothing. No file is refused for being long.
# The budget is wall clock: the deadline is set once, when the watch starts,
# after the job is submitted — the template lookup, the preview and the submit
# come before it, each bounded by the client's timeout — so a slow poll
# shortens the watch by what it took instead of adding to it. When the deadline
# passes, the last wait and its poll can still finish after it.
_IMPORT_POLL_BUDGET_SECONDS = 240.0
_IMPORT_POLL_INTERVAL_SECONDS = 2.0
_TERMINAL_JOB_STATUSES = ("complete", "failed")


async def _await_import_job(client: WipClient, job: dict) -> dict:
    """Watch an import job to its end, or until the watch runs out.

    Either way the answer is the job snapshot: terminal, with the report of
    every row in `result`, or still running, in which case the agent polls
    get_backup_job with the id. The rows are written whichever way the call
    ends — that is the difference from the request that used to hold them.

    The watch runs out on the clock, not on a poll count: the deadline is set
    once, before the first poll.
    """
    deadline = time.monotonic() + _IMPORT_POLL_BUDGET_SECONDS
    while (
        job.get("status") not in _TERMINAL_JOB_STATUSES
        and time.monotonic() < deadline
    ):
        await asyncio.sleep(_IMPORT_POLL_INTERVAL_SECONDS)
        job = await client.get_backup_job(job["job_id"])
    return job


def _auto_mapping(headers: list[str], fields: list[dict]) -> tuple[dict, str | None]:
    """Map file columns to template fields by name (case-insensitive, spaces
    as underscores), or the refusal when no column maps."""
    field_names = {f["name"].lower(): f["name"] for f in fields}
    mapping = {
        header: field_names[header.lower().replace(" ", "_")]
        for header in headers if header.lower().replace(" ", "_") in field_names
    }
    if mapping:
        return mapping, None
    return mapping, (
        f"Error: No columns could be auto-mapped.\n"
        f"CSV columns: {headers}\n"
        f"Template fields: {[f['name'] for f in fields]}\n"
        f"Provide an explicit column_mapping."
    )


def _pre_submit_error(e: Exception) -> str:
    """The answer when the step before the submit fails.

    The template lookup and the preview are the only network calls there: they
    write nothing and submit no job, so there is no job to look for. A read or
    write timeout is not, on its own, a request whose effect is unknown —
    ``_error`` would add "do not retry it before checking what it did", and
    there is nothing to check — so this says a retry is safe. A connect or pool
    timeout says WIP was not reached and nothing was sent, and any other failure
    is reported as it stands; both keep ``_error``'s wording."""
    if isinstance(e, httpx.TimeoutException) and not isinstance(
        e, (httpx.ConnectTimeout, httpx.PoolTimeout)
    ):
        return (
            f"Error: timed out waiting for WIP ({type(e).__name__}). This was the "
            "template lookup or the file preview, which write nothing: no import "
            "was submitted, so calling again is safe."
        )
    return _error(e)


@mcp.tool()
async def import_documents_csv(
    file_path: str,
    template_value: str,
    column_mapping: dict | None = None,
    namespace: str | None = None,
    skip_errors: bool = True,
) -> str:
    """Import documents from a CSV or XLSX file into a template, as a job.

    Reads a local file, maps columns to template fields, and creates
    documents in bulk. If column_mapping is omitted, columns are
    auto-mapped to template fields by matching names (case-insensitive).
    Term fields take human-readable values in the file, as in create_document.
    In a CSV file (not XLSX), a text cell that starts with an apostrophe
    followed by =, +, -, @, tab, carriage return or another apostrophe loses
    that one apostrophe: it is the escape WIP's CSV exports write so a
    spreadsheet does not run the cell as a formula. To import such a value
    literally, double the apostrophe.

    The rows are written as a job, so the answer is the job snapshot: its
    `result` is the report — every row attempted and reported, as
    `skip_errors` says — once `status` is complete or failed. This tool
    watches the job for up to four minutes after the submit (plus the last
    wait and poll), which covers a file of a few thousand rows; when it hands
    back a job that is still running, poll get_backup_job with its job_id. The import goes on
    either way: a long file is not refused, and giving up never stopped it.

    A row that fails validation does not fail the job. A row that meets an
    outage (a service the import needs not answering) does: the job is failed,
    and its result is the report of what was written before it.

    Args:
        file_path: Path to a CSV or XLSX file.
        template_value: Template value code (e.g., 'PATIENT').
        column_mapping: Optional {csv_column: template_field} mapping.
            If omitted, auto-maps columns whose names match field names.
        namespace: Namespace. Uses WIP_MCP_DEFAULT_NAMESPACE if omitted.
        skip_errors: Report a row that fails and go on with the next
            (default: true); false stops at the first failing row and reports
            the rest skipped. A row that meets an outage stops the import
            either way, with the rows after it counted as skipped.
    """
    ns = namespace
    try:
        client = get_client()
        ns = client._ns(namespace)
        p = Path(file_path)
        if not p.exists():
            return f"Error: File not found: {file_path}"

        content = p.read_bytes()

        # The template is resolved in the namespace the documents are written
        # to, once: resolved anywhere else, a same-named template in another
        # namespace would be picked and the rows written against its layout.
        tmpl = await client.get_template_by_value(value=template_value, namespace=ns)
        template_id = tmpl.get("template_id")
        if not template_id:
            raise ValueError(f"template '{template_value}' has no template_id")

        # The preview is only what an auto-mapping needs: the file's headers.
        # (It used to be where the wait was sized from, and a file too large
        # to wait for refused.) An unreadable file is a 422 either way — here
        # or from the import, which parses it too.
        if column_mapping is None:
            preview = await client.preview_import(content, p.name)
            column_mapping, refusal = _auto_mapping(preview.get("headers", []), tmpl.get("fields", []))
            if refusal:
                return refusal
    except Exception as e:
        return _pre_submit_error(e)

    try:
        job = await client.import_documents(
            file_content=content,
            filename=p.name,
            template_id=template_id,
            column_mapping=column_mapping,
            namespace=ns,
            skip_errors=skip_errors,
        )
        job_id = job["job_id"]
    except Exception as e:
        return _error(e, check=(
            f"list the namespace's jobs (list_backup_jobs, namespace "
            f"'{ns or 'the default one'}'): an import that started is there, "
            "with its id, its status and its report; an empty list means nothing was "
            "written. The report gives each row's outcome and counts a row that "
            "changed nothing as succeeded. On a template with identity fields, a row "
            "that matched an existing document adds a version, not a document, so the "
            f"document count of template '{template_value}' grows only by the rows "
            "with new identities."
        ))
    try:
        job = await _await_import_job(client, job)
    except Exception as e:
        # The id is appended here rather than passed as _error's `check`, which
        # carries it only on a read or write timeout: a poll that never
        # connected, or one WIP answered with an error, still leaves a job to
        # follow. And a poll that did not run is not an import that did not
        # run — the job was submitted before the watch began.
        return (
            f"{_error(e)}\n"
            f"That was this call's watch, not the import: the import was submitted "
            f"as job {job_id} before the watch began and does not depend on this "
            f"call. Poll get_backup_job('{job_id}') for its progress and, at the "
            "end, its report."
        )
    return json.dumps(job, indent=2, default=str)


# ===================================================================
# Tools — Event Replay
# ===================================================================


@mcp.tool()
async def start_replay(
    template_value: str | None = None,
    template_id: str | None = None,
    namespace: str | None = None,
    throttle_ms: int = 10,
    batch_size: int = 100,
) -> str:
    """Start replaying stored documents as NATS events.

    Replayed events go to a dedicated NATS stream with metadata.replay=true.
    Use this to onboard new consumers or backfill data. Track it with
    get_replay_status; stop it with cancel_replay.

    Args:
        template_value: Replay documents for this template (optional, replays all if omitted).
        template_id: Alternative to template_value — template ID, value code (e.g., 'PERSON'), or synonym.
        namespace: Namespace to replay from. Uses WIP_MCP_DEFAULT_NAMESPACE if omitted.
        throttle_ms: Delay between events in ms (0-5000, default 10).
        batch_size: Documents per batch (10-1000, default 100).
    """
    try:
        client = get_client()
        namespace = client._ns(namespace)
        filter_config = {"namespace": namespace, "status": "active"}
        if template_value:
            filter_config["template_value"] = template_value
        if template_id:
            filter_config["template_id"] = template_id

        data = await client.start_replay(
            filter_config=filter_config,
            throttle_ms=throttle_ms,
            batch_size=batch_size,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def get_replay_status(session_id: str) -> str:
    """Get the current status of a replay session (published count, total, status)."""
    try:
        data = await get_client().get_replay_session(session_id)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def cancel_replay(session_id: str) -> str:
    """Cancel a replay session and delete its NATS stream."""
    try:
        data = await get_client().cancel_replay(session_id)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def pause_replay(session_id: str) -> str:
    """Pause a running replay session. Can be resumed later.

    Args:
        session_id: The replay session ID.
    """
    try:
        data = await get_client().pause_replay(session_id)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def resume_replay(session_id: str) -> str:
    """Resume a paused replay session.

    Args:
        session_id: The replay session ID.
    """
    try:
        data = await get_client().resume_replay(session_id)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def start_backup(
    namespace: str | None = None,
    include_files: bool = False,
    skip_documents: bool = False,
    include_inactive_templates: bool = False,
) -> str:
    """Start a backup of a namespace. Returns the initial BackupJobSnapshot.

    Backups run in the background; poll get_backup_job to track progress until
    status is 'complete' or 'failed', then download_backup_archive to fetch
    the .zip. The archive contains every entity in every status — inactive
    entities included, since live data references them — plus term relations and
    the registry entries (synonyms travel inside them). Template versions are the
    qualified part: inactive versions nothing in the archive needs are left out by
    default, while every version a document is pinned to, or a carried template
    extends or pins as a nested template, is kept, and a template whose versions
    are all inactive keeps its highest. Pass include_inactive_templates to carry
    every version; a completed job records how many it left out, so the answer is
    on the job without opening the archive. Blob bytes are staged to the server's
    backup scratch dir, not RAM.

    Args:
        namespace: Source namespace (uses WIP_MCP_DEFAULT_NAMESPACE if unset).
        include_files: Include file blobs in the archive.
        skip_documents: Skip documents: neither their rows nor their Registry
            entries travel, and the manifest records include_all_versions false.
        include_inactive_templates: Keep every inactive template version.
    """
    try:
        data = await get_client().start_backup(
            namespace=namespace,
            include_files=include_files,
            skip_documents=skip_documents,
            include_inactive_templates=include_inactive_templates,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def start_restore(
    namespace: str,
    archive_path: str,
    mode: str = "restore",
    target_namespace: str | None = None,
    namespace_map: dict[str, str] | None = None,
    on_clash: str = "skip",
    older_versions: str = "retire",
    add_missing: bool = False,
    extend_terminologies: bool = False,
    align_templates: bool = False,
    carry_retirements: bool = False,
    skip_documents: bool = False,
    skip_files: bool = False,
    batch_size: int = 500,
    dry_run: bool = False,
    drop_stale_reporting: bool = False,
    drop_unresolved_edges: bool = False,
    allow_failed_verify: bool = False,
    allow_missing_identity: bool = False,
) -> str:
    """Restore from a local archive file. Returns the initial BackupJobSnapshot.

    Three modes. 'restore' and 'merge' are ID-preserving; 'fresh' re-mints
    every id. 'restore' writes each namespace in the archive back to ITSELF.
    'merge' does too, except where it is redirected: a single-namespace
    archive into another namespace (target_namespace), or each namespace of a
    multi-namespace archive into its own target (namespace_map). Writing under
    a different name otherwise is mode='fresh'. Admin permission is required
    on every namespace the archive carries, and on every destination a
    redirect names.

    mode='restore' (default) requires every target namespace to be EMPTY and
    inserts the archive wholesale, preserving every id.

    mode='fresh' keeps NOTHING: every terminology, term, template, document
    and file is registered anew with a Registry-minted id, and every reference
    between them is rewritten. That is what lets a namespace be restored
    BESIDE the one it came from — two live copies cannot share a canonical id.
    A single-namespace archive takes target_namespace; a multi-namespace
    archive takes namespace_map, an explicit {source: target} covering EVERY
    namespace it carries — there is no implicit default, because an unmapped
    namespace restored to its old name would collide with the live original.
    Several sources may map to one target; Registry-key collisions between
    them (e.g. the same template value on both sides) refuse at plan time —
    merging same-keyed content is what mode='merge' is for. Cross-namespace
    references between archived namespaces follow their entities to the new
    names. Every target must be empty; a target may equal its source name
    only when that namespace is absent. Identities are provisioned as
    reserved (which do not resolve) and activated in one step at the end, so
    a job that dies partway leaves an invisible, reconcilable namespace
    rather than a half-live one.

    mode='merge' takes the archive as a delta against a namespace that already
    holds data, in two passes. First it checks that both sides' DEFINITIONS —
    terminologies, terms and templates — are compatible by content rather than
    by ID, and refuses if they are not: documents cannot be merged under
    definitions the two sides disagree on. That pass also learns which
    definitions are the same thing under different IDs, so an archive from
    another install works without any extra parameter. Changing the target's
    definitions is opt-in: add_missing inserts terminologies and templates it
    lacks, extend_terminologies adds missing terms, carry_retirements retires
    the target's active terms the archive retired. With all three off a merge
    changes none of the target's definitions: a term the archive retired stays
    active, and the job reports how many (retirements_not_carried). Where a
    definition matches but its label, description or a term's names differ,
    the target's win and the difference is reported (under
    extend_terminologies the target's copy of an active term also gains the
    archive's names; a target term that is not active gains none, and a term
    the archive retired gives none).
    Templates are matched by (value, version) unless align_templates is set;
    a template the target holds with no version number in common with the
    archive is refused, naming align_templates. See its description below.

    Then documents merge under on_clash — 'skip' (default) keeps the target's
    version, 'overwrite' appends the archive's latest version on top of the
    target's head, keeping both histories (on a versioned:false template it
    replaces the single version in place instead), and 'newer' does what
    'overwrite' does but ONLY where the archive's copy has a more recent
    updated_at. A tie keeps the target, as does a missing or unparseable
    timestamp on either side (reported as a job warning). Across two installs
    'newer' is only as reliable as the two machines' clocks: UTC removes
    timezone error, not skew. When a version is appended, older_versions
    decides the target's versions underneath it: 'retire' (default)
    soft-deletes them, as a normal write does, so the document keeps one
    active version; 'keep' leaves them active alongside it. A merge refuses outright
    only when one ID names two different entities across the two sides.

    dry_run is exact for a merge: the plan is computed before anything is
    written, so the report is what a real run would do, and it still fails on
    what a real run would refuse. A real merge writes in two steps across all
    namespaces — every namespace's definitions first, then every namespace's
    documents, files and remaining entries. A failure anywhere in those
    writes fails the job with result_kind merge_partial: the merge did not
    complete, and the state of the namespace being written is undefined —
    some or all of its writes may have landed. Run the merge again;
    details.written lists, per target, what is known to have landed.

    Reporting never stops a restore: the documents are what a restore protects,
    and the reporting tables are rebuilt from them. Two reporting moments are
    left. Before any write, the preconditions still refuse — a restore target
    whose reporting schema already holds tables needs drop_stale_reporting=True
    (which drops that schema first; a merge lands in a live namespace, so only
    unusable bookkeeping refuses there). After the documents, the run triggers
    the namespace batch sync, waits while reporting-sync says it is still
    working, and records reporting-sync's own verdict on the job —
    result.reporting_verification (see get_backup_job) is verified, failed (rows
    or tables proved missing) or unverified (nothing could be settled), with the
    reasons and the batch sync to re-run. A failed or unverified verdict
    completes the job WITH warnings, never as a failed job. Use
    check_reporting_parity for the same verification any time.

    The archive at archive_path is uploaded as multipart and a job is queued.
    Poll get_backup_job to track progress.

    Args:
        namespace: URL-path namespace. Admin is asked on it unless
            target_namespace is given (then on that) or a fresh restore is
            given only namespace_map (then on the map's targets alone).
        archive_path: Local filesystem path to the .zip archive to upload.
        mode: 'restore' (empty target, ids preserved), 'merge' (existing
            namespace, ids preserved) or 'fresh' (new namespace, ids re-minted).
        target_namespace: Where to write — honoured or refused, never
            ignored. 'restore' writes the archive's namespace to itself and
            refuses a different value; 'merge' of a single-namespace archive
            writes into this namespace; 'fresh' on a single-namespace archive
            requires it. A multi-namespace archive takes no target here —
            redirect its namespaces with namespace_map. The `namespace`
            argument is not the destination.
        namespace_map: Merge and fresh only — {source: target} for EVERY
            namespace the archive carries, e.g. {"kb": "kb2", "library":
            "library2"}. A merge keeps every id and writes each namespace into
            its own target, rewriting the arriving rows and the references
            between them to carry the new names; each target must exist, the
            archive's ids must be free on this install, and one destination per
            source. 'fresh' needs it for a multi-namespace archive, and there
            several sources may map to one target. Mutually exclusive with
            target_namespace.
        on_clash: Merge only — 'skip', 'overwrite' or 'newer' for clashing
            documents.
        older_versions: Merge only — 'retire' (default) or 'keep': whether
            the target's older versions are soft-deleted when 'overwrite' or
            'newer' appends the archive's version on top of them.
        add_missing: Merge only — insert terminologies and templates the
            target does not have, instead of refusing.
        extend_terminologies: Merge only — add terms the target's terminology
            is missing, and give the target's copy of an active term the names
            only the archive's copy has; a target term that is not active
            (deprecated or inactive) gains none, and a term the archive
            retired gives none.
        align_templates: Merge only — for an archive from another install,
            whose template version numbers do not line up with the target's
            (a fresh bootstrap holds v1 while the archive's history runs to
            v6). Templates match by value. Only versions the arriving
            documents use are decided (with the versions those name); the
            rest are history, never judged. Each decided version maps onto
            the target version whose schema can take its documents (same
            schema, or only added optional fields and removed fields the
            documents leave empty), and documents are re-pinned to it.
            Documents no target version can take are listed on the job
            (result template_alignment.unplaceable_documents) and not
            merged. Each version's outcome (mapped, unplaced, held, history,
            refused) is on template_alignment.templates[].versions[]. A
            template that is the same on both sides (one install minted it)
            is matched by version number, as without the option.
            Dry-run first.
        carry_retirements: Merge only — retire the target's active terms
            that the archive has retired, with the archive's reason and
            replacement. Without it they stay active and are reported as
            kept.
        skip_documents: Skip documents (definitions only).
        skip_files: Skip file blobs.
        batch_size: Bulk-insert batch size (1-500).
        dry_run: Report what would happen without writing anything.
        drop_stale_reporting: Drop a stale reporting schema before restoring
            instead of refusing. A dry run reports the would-drop only.
        drop_unresolved_edges: Leave out edge documents whose source_ref or
            target_ref points at a document neither in the archive nor on this
            install; the job result and the restore provenance list each one.
            Plain reference fields keep their value either way, and the result's
            referents.unresolved_references lists the documents that keep one.
        allow_failed_verify: Restore an archive whose own verification failed.
            An archive written by an archive transform records the transform's
            verify verdict in its derived_from chain; when the newest step says
            'fail', the archive is known to be broken and every mode refuses it
            (dry runs included) unless this is set. Then it restores with a
            warning, and the restore provenance records accepted_failed_verify.
        allow_missing_identity: mode='restore' only. Restore an archive that
            carries entity rows but no registry identity rows (an export made
            without synonyms); such a restore otherwise refuses, because
            nothing in the restored namespace would resolve by id. Then it
            restores with a warning. Rejected for merge and fresh.
    """
    try:
        data = await get_client().start_restore(
            namespace=namespace,
            archive_path=archive_path,
            mode=mode,
            target_namespace=target_namespace,
            namespace_map=namespace_map,
            on_clash=on_clash,
            older_versions=older_versions,
            add_missing=add_missing,
            extend_terminologies=extend_terminologies,
            align_templates=align_templates,
            carry_retirements=carry_retirements,
            skip_documents=skip_documents,
            skip_files=skip_files,
            batch_size=batch_size,
            dry_run=dry_run,
            drop_stale_reporting=drop_stale_reporting,
            drop_unresolved_edges=drop_unresolved_edges,
            allow_failed_verify=allow_failed_verify,
            allow_missing_identity=allow_missing_identity,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        # The archive upload is answered only once it has been read, so a
        # timeout can come before the job exists: there is no id to poll.
        return _error(e, check=(
            "list_backup_jobs: a restore job created for this archive is listed "
            "there, with its status, even though no job id came back."
        ))


@mcp.tool()
async def validate_namespace(
    namespace: str,
    check_term_refs: bool = True,
    check_identity: bool = True,
    limit: int = 0,
) -> str:
    """Check that a namespace's data is internally consistent. Returns a job.

    Verifies four things across every document in the namespace: that every
    reference resolves — template, term, document, file — that every
    document's stored identity hash still matches its own data, that each
    document's current version has a value for every field its pinned template
    version declares mandatory (nested objects and array items against their
    own pinned versions), and that no `document_id` is held by two namespaces. A
    document is validated only when written, so one placed on a version it does
    not satisfy is otherwise found only when its next PATCH is refused. A pin to
    a template version that was retired later is a finding only on a document's
    current version: a superseded version keeps its pin as expected history, so
    an evolved namespace validates clean.

    This is the referential twin of check_reporting_parity: that one compares
    PostgreSQL against MongoDB, this one compares MongoDB against itself.

    It matters most after a restore. A restore writes documents straight to
    MongoDB and validates NOTHING while writing — deliberately, because
    per-record validation would undo the bulk write path that makes restore
    fast — so this is where a restored namespace actually gets checked. Every
    restore starts one of these automatically per namespace it wrote and
    records the job ids on its own record; call this for the same check on
    demand.

    Scanning a whole namespace takes time, so it runs as a job: poll
    get_backup_job for progress and the result. Findings do not fail the job —
    it completes, and `result.status` is healthy, warning, error or
    incomplete (a check could not run because a store did not answer), with
    `result.issues` carrying a capped sample and `result.issues_truncated`
    saying how many more there were. A check these parameters switched off is
    neither a finding nor an unchecked one: `result.summary.checks_disabled`
    names it, so a `healthy` with a check listed there covers less than the
    same verdict with an empty list.

    The identity check is the one nothing else performs. A document's identity
    hash decides whether a write becomes a new version or a new document, it
    is written once at create time, and one that has drifted from its own
    content stays wrong silently until the next write on that identity lands
    in the wrong place.

    Args:
        namespace: The namespace to verify.
        check_term_refs: Check term references (one cached lookup per distinct
            term, so cost scales with vocabulary size, not document count).
        check_identity: Recompute and compare identity hashes.
        limit: Stop after this many documents (0 = all).
    """
    try:
        data = await get_client().start_validation(
            namespace=namespace,
            check_term_refs=check_term_refs,
            check_identity=check_identity,
            limit=limit,
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def get_backup_job(job_id: str) -> str:
    """Get the current state of a job: a backup, a restore, a namespace
    validation or a CSV/XLSX document import (its `kind`).

    Returns a BackupJobSnapshot; its fields are described in the Document
    Store's served spec. Poll this to track progress. A validation's findings
    and an import's row report are in `result` (an import's carries the
    counts written so far while it runs). A completed backup's `result` says
    what its archive left out: `template_versions_left_out` in total, 0 when
    nothing was, and per namespace under `namespaces`, which holds only the
    namespaces that left any out.

    A completed restore or merge is not proof that reporting caught up:
    read result.reporting_verification.status — verified, failed (reporting
    proved rows or tables missing; the per-namespace entries carry reporting-
    sync's reasons, and the job's warnings name the batch sync to re-run) or
    unverified (nothing could be settled: reporting-sync or template-store did
    not answer, documents were skipped, or a fresh restore, which does not
    wait for reporting). A restore never halts on reporting.
    """
    try:
        data = await get_client().get_backup_job(job_id)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def list_backup_jobs(
    namespace: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> str:
    """List recent jobs (backup, restore, validation, import), optionally filtered.

    Args:
        namespace: Filter by namespace.
        status: Filter by status ('pending', 'running', 'complete', 'failed').
        limit: Max jobs to return (1-500, default 50).
    """
    try:
        data = await get_client().list_backup_jobs(
            namespace=namespace, status=status, limit=limit
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def download_backup_archive(job_id: str, dest_path: str) -> str:
    """Download a completed backup archive to a local file.

    Streams the .zip from the document-store to dest_path. Job must be a
    backup job in 'complete' status. Parent directories of dest_path are
    created automatically.

    Args:
        job_id: The backup job ID.
        dest_path: Local filesystem path to write the .zip to.
    """
    try:
        data = await get_client().download_backup_archive(job_id, dest_path)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def delete_backup_job(job_id: str) -> str:
    """Delete a job (backup, restore, validation or import) and its archive
    file, when it has one.

    Cannot delete a pending or running job. Removes the MongoDB record and
    the archive, wherever it is stored.
    """
    try:
        data = await get_client().delete_backup_job(job_id)
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def get_sync_status() -> str:
    """Get the reporting-sync service status.

    Shows NATS connection, PostgreSQL connection, events processed/failed,
    and tables managed. Useful for diagnosing sync issues.
    """
    try:
        data = await get_client().get_sync_status()
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


@mcp.tool()
async def check_reporting_parity(
    namespace: str,
    include_counts: bool = True,
) -> str:
    """Verify the PostgreSQL reporting layer reflects MongoDB for a namespace.

    The one-call answer to "why does the reporting layer look empty". Per
    sync-enabled template: table present in the namespace's schema, columns
    matching what the sync would build, bookkeeping row recorded, and
    (with include_counts) expected-vs-actual row counts using the same
    document query the batch sync consumes. With counts it also compares the
    tables reporting derives from def-store for the namespace — terminologies,
    terms, term relations, term names and the term closure. Also reports
    namespace-level state: schema presence, table count, and whether the sync
    bookkeeping tables are usable at all (a pre-namespace-keying database is
    named explicitly, with remediation).

    `verdict` is the one answer to branch on, with `reasons` behind it:
    `verified` (every check ran and found nothing missing), `failed` (a check
    proved rows or tables missing) or `unverified` (nothing could be settled:
    a store did not answer, this namespace's batch sync is still running, or
    there was nothing to check). A check that could not run is never reported
    as a clean one. A sync in flight is settled only over the surfaces that
    were compared: a template whose rows cannot be counted against its
    documents (sync_strategy all_versions, `counts_comparable=false`) leaves
    the verdict open.

    `counts_included` says what the check looked at: with include_counts=false
    no row was counted and no terminology or term table compared, so a
    `verified` there covers structure alone — the tables and their columns —
    and says nothing about whether the documents reached them.

    Interpreting results:
    - structural_issues > 0: tables missing or mis-shaped — check the
      per-template rows for missing_columns / legacy_table / errors.
    - legacy_table true on a template: a pre-split physical table still
      occupies the entity's bare name, shadowing the per-version layout.
      Needs explicit operator action (drop the legacy table, then re-run
      the batch sync) — the platform never auto-drops it.
    - count_mismatches > 0: sync is behind or blocked — re-run the batch
      sync (or check get_sync_status) and re-check. actual_rows aggregates
      across a template's per-version tables (version_tables lists them;
      view_present confirms the entity view). Each template counts only its
      own rows, also when several templates write to one table.
    - unclaimed_rows non-empty (with include_counts): a template table holds
      live rows that no syncing template counts, usually rows of a template
      whose sync was turned off, or that no longer exists. No sync removes
      them and the self-heal leaves them to an operator: find their
      template_id in the table and delete those rows. An entry with error
      set (and rows null) is a table the check could not read; the verdict
      is then unverified.
    - bookkeeping_tables_ok false: the reporting database predates the
      namespace-keyed bookkeeping — doc-type sync cannot work until
      remediated (wipe the reporting volume or apply the named ALTER).
    - derived_issues > 0: a terminology table, a term table or a registered
      view is incomplete. derived_tables (with include_counts) names the table
      and an issue: terminologies_mismatch / terms_mismatch /
      term_relations_mismatch (active rows differ from def-store — re-run the
      namespace batch sync), term_names_missing (same remedy),
      term_closure_stale (the closure lags its terms and
      relations — briefly normal right after a term write; otherwise re-run
      the batch sync), check_failed (the check itself could not run; see
      error). views lists each registered view with present=false when it
      is gone — re-register it. ok is true only when all of these pass.
      Reporting-sync also runs this check by itself on an interval and
      repairs gaps it sees twice in a row; GET /api/reporting-sync/
      parity/status shows its last pass and repairs, so a gap may already
      be healing.

    Args:
        namespace: Namespace to verify.
        include_counts: Include row-count parity (slower). Pass false for
            the cheap structure-only check, whose answer carries
            counts_included=false.
    """
    try:
        data = await get_client().check_reporting_parity(
            namespace, include_counts=include_counts
        )
        return json.dumps(data, indent=2, default=str)
    except Exception as e:
        return _error(e)


# ===================================================================
# Schema patching — enrich tools with OpenAPI-derived field schemas
# ===================================================================


def _patch_tool_schemas():
    """Extend tools with their OpenAPI-derived field lists and parameter schemas.

    Runs at import time from _generated_schemas.py alone, which ships inside
    the package, so a container, a source checkout and a stdio run serve the
    same descriptions. A tool's prose is its docstring; the generated field
    list is appended to it, never substituted for it.
    """
    from ._generated_schemas import TOOL_FIELD_DOCS, TOOL_PARAMS, TOOL_SCHEMAS

    tools = {t.name: t for t in mcp._tool_manager.list_tools()}
    unknown = (set(TOOL_FIELD_DOCS) | set(TOOL_PARAMS)) - set(tools)
    if unknown:
        raise RuntimeError(
            f"_generated_schemas.py names tools that are not registered: "
            f"{sorted(unknown)} — update tools.yaml and regenerate"
        )

    for tool_name, field_docs in TOOL_FIELD_DOCS.items():
        tool = tools[tool_name]
        tool.description = f"{(tool.description or '').rstrip()}\n\n{field_docs}"

    for tool_name, mapping in TOOL_PARAMS.items():
        props = tools[tool_name].parameters.get("properties", {})
        param_name = mapping["param_name"]
        if param_name not in props:
            raise RuntimeError(
                f"{tool_name} has no parameter {param_name!r} for "
                f"{mapping['schema_ref']} — update tools.yaml and regenerate"
            )
        openapi_schema = TOOL_SCHEMAS[mapping["schema_ref"]]
        if mapping["param_type"] == "list":
            props[param_name] = {
                "type": "array",
                "items": openapi_schema,
                "description": props[param_name].get("description", ""),
            }
        else:
            merged = dict(openapi_schema)
            if "description" in props[param_name]:
                merged.setdefault("description", props[param_name]["description"])
            props[param_name] = merged


_patch_tool_schemas()


# ---------------------------------------------------------------------------
# Read-only mode: WIP_MCP_MODE=readonly removes all write tools
# ---------------------------------------------------------------------------

WRITE_TOOLS = frozenset({
    # Terminologies
    "create_terminology",
    "create_terminologies_bulk",
    "update_terminology",
    "delete_terminology",
    "restore_terminology",
    # Terms
    "create_terms",
    "update_term",
    "delete_term",
    "deprecate_term",
    "merge_terms",
    # reconcile_terminology creates, updates and deprecates terms through
    # the same doors as the three term tools above; its dry_run default is
    # no reason to expose it in read-only mode.
    "reconcile_terminology",
    # Relations
    "create_term_relations",
    "delete_term_relations",
    # Templates
    "create_template",
    "create_templates_bulk",
    "create_edge_type",
    "update_template",
    "activate_template",
    "deactivate_template",
    "reactivate_template",
    "add_edge_type_endpoints",
    # Documents
    "create_document",
    "create_documents_bulk",
    "update_document",
    "delete_document",
    "delete_documents_bulk",
    # migrate_documents writes new doc versions pinned to the target
    # template version (dry_run=False); it shipped without being added
    # here and readonly servers kept exposing it.
    "migrate_documents",
    # Files
    "upload_file",
    "delete_file",
    "reactivate_file",
    "hard_delete_file",
    # Import
    "import_terminology",
    "import_documents_csv",
    # Registered reporting views
    "register_reporting_view",
    "delete_reporting_view",
    # Replay
    "start_replay",
    "cancel_replay",
    "pause_replay",
    "resume_replay",
    # Backup / Restore
    "start_backup",
    "start_restore",
    "delete_backup_job",
    # Registry write ops
    "add_synonym",
    "remove_synonym",
    "merge_entries",
    # Namespace
    "create_namespace",
    "upsert_namespace",
    "delete_namespace",
    # Grants + API keys (CASE-450 — the api-key pair was missing here
    # before: a readonly server could still mint/revoke keys)
    "create_grant",
    "revoke_grant",
    "create_api_key",
    "revoke_api_key",
})


def _apply_read_only_mode():
    """Remove write tools when WIP_MCP_MODE=readonly."""
    mode = os.getenv("WIP_MCP_MODE", "").lower()
    if mode != "readonly":
        return

    removed = []
    for tool_name in WRITE_TOOLS:
        try:
            mcp._tool_manager.remove_tool(tool_name)
            removed.append(tool_name)
        except (KeyError, ValueError):
            pass  # Tool not registered (shouldn't happen, but safe)

    # Update server instructions to reflect read-only mode
    mcp._mcp_server.instructions = (
        "World In a Pie (WIP) — a universal template-driven document storage "
        "system. This server is running in READ-ONLY mode. You can discover "
        "WIP's data model, query data, search, and run reports, but you "
        "CANNOT create, modify, or delete any entities. "
        "KEY CAPABILITIES: (1) Terms support ontology relations (is_a, "
        "part_of, etc.) for hierarchical data modeling — use "
        "get_term_hierarchy. (2) A PostgreSQL reporting layer enables SQL "
        "aggregations, cross-template JOINs, and analytics via run_report_query. "
        "Read the wip://conventions and wip://data-model resources to "
        "understand WIP's data model before querying."
    )

    print(
        f"MCP read-only mode: removed {len(removed)} write tools, "
        f"{len(mcp._tool_manager.list_tools())} tools available",
        file=sys.stderr,
    )


_apply_read_only_mode()


# ===================================================================
# Entry point
# ===================================================================


def allowed_hosts_from_env() -> list[str]:
    """The hosts the network transport accepts besides localhost: the
    values of MCP_ALLOWED_HOST and MCP_ALLOWED_SERVICE_HOST, set and
    distinct, in that order."""
    hosts: list[str] = []
    for var in ("MCP_ALLOWED_HOST", "MCP_ALLOWED_SERVICE_HOST"):
        value = (os.getenv(var) or "").strip()
        if value and value not in hosts:
            hosts.append(value)
    return hosts


def allow_hosts(transport_security, hosts: list[str]) -> None:
    """Add each host, with any port, to the SDK's DNS-rebinding allow-lists
    (Host, and an https Origin)."""
    for host in hosts:
        transport_security.allowed_hosts.extend([host, f"{host}:*"])
        transport_security.allowed_origins.extend([f"https://{host}", f"https://{host}:*"])


def build_network_app(transport: str):
    """The Starlette app for a network transport ("streamable-http" or "sse").

    Every inbound request must carry an `X-API-Key` the Registry accepts, and
    every backend call a tool makes acts with that same key, never with this
    server's own. A caller therefore gets exactly the authority of the key it
    presents: an app's namespace-scoped key stays scoped through the MCP
    server. A valid key is remembered for a short time, so the Registry is
    asked once per caller rather than per message.

    MCP_ALLOW_UNAUTHENTICATED=1 (local development only) skips the check and
    acts with the configured key (WIP_API_KEY > MASTER_API_KEY > API_KEY >
    WIP_API_KEY_FILE) when a request presents none. `/health` stays
    unauthenticated for probes.
    """
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    from .client import require_caller_key

    authenticate = os.getenv("MCP_ALLOW_UNAUTHENTICATED") != "1"
    if authenticate:
        require_caller_key()
    else:
        print(
            f"WARNING: MCP_ALLOW_UNAUTHENTICATED=1 — serving {transport} WITHOUT "
            "authentication. Anyone who can reach this port gets the configured "
            "key's access through the AI tools. Local development only.",
            file=sys.stderr,
        )

    # Configure allowed hosts for DNS rebinding protection: the short name
    # same-network clients and the router use (MCP_ALLOWED_HOST), and the
    # name the public edge dials, which on k8s is the Service FQDN
    # (MCP_ALLOWED_SERVICE_HOST).
    if mcp.settings.transport_security:
        allow_hosts(mcp.settings.transport_security, allowed_hosts_from_env())

    # Create the transport-appropriate Starlette app
    starlette_app = (
        mcp.streamable_http_app() if transport == "streamable-http"
        else mcp.sse_app()
    )

    # /health — unauthenticated liveness probe. Lets orchestrators
    # (compose, k8s) check the server is up without needing to know
    # the API key. Returns 200 OK as long as the uvicorn worker is
    # serving requests. Registered BEFORE the auth middleware so the
    # middleware's path-skip list can exempt it cleanly.
    # It carries the build-provenance block (sha/built_at/image_tag) every
    # platform service reports. Imported here because only the network
    # transports need it; stdio runs without wip-auth.
    from wip_auth.build_info import build_metadata

    from . import __version__

    build = build_metadata(__version__)

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "service": "mcp-server", "build": build})

    starlette_app.router.routes.append(Route("/health", health, methods=["GET"]))

    if authenticate:
        from starlette.middleware.base import BaseHTTPMiddleware

        _UNAUTH_PATHS = {"/health"}

        class ApiKeyMiddleware(BaseHTTPMiddleware):
            # Header only: a key in the query string ends up in access and
            # proxy logs.
            async def dispatch(self, request: Request, call_next):
                if request.url.path in _UNAUTH_PATHS:
                    return await call_next(request)
                key = request.headers.get("x-api-key") or ""
                try:
                    valid = bool(key) and await _key_is_valid(key)
                except KeyCheckUnavailable as e:
                    return JSONResponse(
                        {"error": f"Cannot check the API key right now: {e}"},
                        status_code=503,
                    )
                if not valid:
                    return JSONResponse(
                        {"error": "Missing or invalid API key. Pass X-API-Key header."},
                        status_code=401,
                    )
                return await call_next(request)

        starlette_app.add_middleware(ApiKeyMiddleware)

    # Per-client rate limit, the same rule and WIP_RATE_LIMIT as every WIP
    # service: a request that came through Caddy (it carries
    # X-Forwarded-For) is limited per client address; one without it, and
    # /health, is not. Added last so it runs first: a flood of made-up keys
    # is shed here instead of each costing a Registry key check (only valid
    # keys are cached). Imported here because only the network transports
    # need it; stdio runs without wip-auth.
    from wip_auth.ratelimit import setup_rate_limiting

    setup_rate_limiting(starlette_app)

    return starlette_app


class KeyCheckUnavailable(Exception):
    """The Registry could not be asked whether a key is valid."""


# sha256(key) -> monotonic expiry of a positive check. Only valid keys are
# remembered, briefly, so a revoked key stops working within the TTL.
_valid_keys: dict[str, float] = {}
_VALID_KEY_TTL_SECONDS = 30.0


async def _key_is_valid(key: str) -> bool:
    """Does the Registry accept `key`? Any authenticated key may list the
    namespaces it can see (possibly none), so 200 means valid and 401/403
    means not; anything else is a failed check, never a pass."""
    import hashlib
    import time

    import httpx

    digest = hashlib.sha256(key.encode()).hexdigest()
    now = time.monotonic()
    if _valid_keys.get(digest, 0.0) > now:
        return True
    client = get_client()
    try:
        async with httpx.AsyncClient(timeout=10.0, verify=client._verify_tls) as http:
            resp = await http.get(
                f"{client.registry_url}/api/registry/namespaces",
                headers={"X-API-Key": key},
            )
    except httpx.HTTPError as e:
        raise KeyCheckUnavailable(f"Registry unreachable ({type(e).__name__})") from e
    if resp.status_code == 200:
        _valid_keys[digest] = now + _VALID_KEY_TTL_SECONDS
        return True
    if resp.status_code in (401, 403):
        return False
    raise KeyCheckUnavailable(f"Registry answered {resp.status_code}")


def main():
    if "--http" in sys.argv:
        transport = "streamable-http"
    elif "--sse" in sys.argv:
        transport = "sse"
    else:
        transport = "stdio"

    if transport == "stdio":
        mcp.run(transport="stdio")
    else:
        import uvicorn

        starlette_app = build_network_app(transport)

        # Allow port override via env var (default: FastMCP's 8000)
        port = int(os.getenv("MCP_PORT", mcp.settings.port))
        host = os.getenv("MCP_HOST", "0.0.0.0")  # nosec B104  # a container must listen on every interface to be reachable

        config = uvicorn.Config(
            starlette_app,
            host=host,
            port=port,
            log_level=mcp.settings.log_level.lower(),
        )
        # After uvicorn.Config, which sets up uvicorn's loggers: the
        # container healthcheck asks /health every few seconds, and a line
        # per probe buries real requests and fills the host's journal. The
        # HTTP transport carries wip-auth already (rate limiting).
        from wip_auth.logging_setup import quiet_health_probes
        quiet_health_probes()
        server = uvicorn.Server(config)
        import anyio
        anyio.run(server.serve)


if __name__ == "__main__":
    main()
