"""API request and response models for the Document Store."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Canonical bulk-response models live in wip_auth.bulk_models (CASE-395).
# Re-exported here under the document-store-facing names so existing
# callers keep working without re-defining the schema.
from wip_auth.bulk_models import (
    DocumentBulkResponse as BulkResponse,
)
from wip_auth.bulk_models import (
    DocumentBulkResultItem as BulkResultItem,  # noqa: F401
)

from .document import DocumentMetadata, DocumentStatus
from .file import FileMetadata, FileStatus
from .numbers import refuse_unstorable_numbers


class StrictModel(BaseModel):
    """Base for API request models — rejects unknown fields."""
    model_config = ConfigDict(extra='forbid')


# ============================================================================
# Document Creation
# ============================================================================

class DocumentCreateRequest(StrictModel):
    """Request to create or update a document."""

    template_id: str = Field(
        ...,
        description="Template ID to validate against"
    )
    template_version: int | None = Field(
        default=None,
        description="Specific template version to validate against (default: latest)"
    )
    document_id: str | None = Field(
        default=None,
        description=(
            "With version: the pre-assigned document ID of a restore or "
            "migration, which the Registry uses as-is. Without version: the "
            "document this write updates — it must be the one the identity "
            "resolves to, or the item is refused (invalid_request, "
            "details.rule document_id_mismatch)."
        )
    )
    version: int | None = Field(
        default=None,
        description="Pre-assigned version (for restore/migration — skips Registry and version computation when used with document_id)"
    )
    namespace: str = Field(
        ...,
        description="Namespace for the document"
    )
    data: dict[str, Any] = Field(
        ...,
        description="Document content"
    )
    created_by: str | None = Field(
        default=None,
        description=(
            "A free-text note on who created it, kept as the actor_note of the "
            "row this write stores: the new version, or the overwritten row on "
            "a versioned: false template. A write answered unchanged stores "
            "nothing and leaves the stored note as it is. created_by is the "
            "authenticated caller"
        )
    )
    metadata: dict[str, Any] | None = Field(
        default=None,
        description="Custom metadata"
    )

    @field_validator("metadata")
    @classmethod
    def _metadata_numbers_are_storable(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        return refuse_unstorable_numbers(v, "metadata")

    synonyms: list[dict[str, Any]] | None = Field(
        default=None,
        description="Optional synonym composite keys to register for this document in the Registry"
    )
    on_synonym_conflict: Literal["fail", "warn"] = Field(
        default="fail",
        description=(
            "How to handle an inline synonym that the Registry refuses (e.g. "
            "already owned by a different entry). 'fail' (default): the whole "
            "create fails, the document is NOT created, and any synonyms/entry "
            "allocated for it are rolled back — use this when the synonyms are "
            "load-bearing (e.g. you rely on original IDs to resolve after "
            "import). 'warn': the document is created and the refused synonyms "
            "are reported in `warnings`. A Registry that cannot answer (unreachable "
            "or an error status) is not a refusal: the create fails with "
            "registry_error in either mode."
        ),
    )


class DocumentResponse(BaseModel):
    """Response containing a document."""

    @model_validator(mode="after")
    def _revision_defaults_to_version(self) -> "DocumentResponse":
        if self.revision is None:
            self.revision = self.version
        return self

    document_id: str
    namespace: str
    template_id: str
    template_version: int
    template_value: str | None = Field(
        default=None,
        description="Template value (e.g., PLANNED_VISIT)"
    )
    identity_hash: str = ""
    version: int
    revision: int | None = Field(
        default=None,
        description=(
            "Token to send as if_match on a PATCH of this document; equal to "
            "version except on a row overwritten in place (versioned:false), "
            "where it counts the writes"
        ),
    )
    data: dict[str, Any]
    term_references: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Resolved term IDs for term fields (legacy)"
    )
    references: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Resolved references for reference type fields"
    )
    file_references: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Resolved file references for file fields"
    )
    status: DocumentStatus
    created_at: datetime
    created_by: str | None
    updated_at: datetime
    updated_by: str | None
    actor_note: str | None = Field(
        default=None,
        description="The caller's own text on who acted, sent with the write that made this version or the delete that retired it",
    )
    metadata: DocumentMetadata

    # Latest version info - populated when returning document
    is_latest_version: bool = Field(
        default=True,
        description="Whether this is the latest version of the document"
    )
    latest_version: int | None = Field(
        default=None,
        description="The latest version number for this document_id"
    )

    model_config = ConfigDict(from_attributes=True)


class DocumentCreateResponse(BaseModel):
    """Response after creating/updating a document."""

    @model_validator(mode="after")
    def _revision_defaults_to_version(self) -> "DocumentCreateResponse":
        if self.revision is None:
            self.revision = self.version
        return self

    document_id: str
    namespace: str
    template_id: str
    template_value: str | None = Field(
        default=None,
        description="Template value (e.g., PLANNED_VISIT)"
    )
    identity_hash: str = ""
    version: int
    template_version: int | None = Field(
        default=None,
        description="Template version the document is pinned to",
    )
    revision: int | None = Field(
        default=None,
        description=(
            "Token to send as if_match on the next PATCH; equal to version "
            "except on a row overwritten in place (versioned:false)"
        ),
    )
    is_new: bool = Field(
        ...,
        description="True if this is a new document, False if it's a new version"
    )
    previous_version: int | None = Field(
        default=None,
        description="Previous version number if this is an update"
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Non-blocking validation warnings"
    )


# ============================================================================
# Document Listing
# ============================================================================

class DocumentListResponse(BaseModel):
    """Response containing a list of documents."""

    items: list[DocumentResponse]
    total: int
    page: int
    page_size: int
    pages: int
    next_cursor: str | None = Field(
        default=None,
        description="Cursor for the next page (MongoDB _id of its last item), "
                    "in cursor mode (start it with cursor=start). Null on the "
                    "last page and in offset pagination."
    )


# ============================================================================
# Relationships endpoint with optional peer projection (CASE-303)
# ============================================================================

class PeerProjection(BaseModel):
    """Compact projection of a peer entity document for ?include=peers.

    The relationships endpoint returns edge documents (relationship templates).
    When ?include=peers is set, each item gains a peer field carrying the
    entity at the OTHER end of the edge — direction-agnostic, latest active
    version, projected down to the at-a-glance fields needed to render a
    relationship sidebar without an N+1 fetch.

    Field set is determined by the peer template's `header_fields`
    declaration, falling back to `identity_fields`, and finally
    to {title, doc_status} for templates with neither. `header_fields`
    may reference data paths (bare names → data.<name>) or audit paths
    (metadata.custom.<name>), so both `data` and `metadata` are surfaced
    on the projection.
    """

    document_id: str
    namespace: str
    template_id: str
    template_value: str | None = None
    status: DocumentStatus
    data: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Projected data fields from the peer doc — populated per the "
            "peer template's header_fields (or identity_fields fallback)."
        )
    )
    metadata: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Projected metadata fields. Only populated when the peer "
            "template's header_fields references metadata.custom.<name> paths."
        )
    )


class RelationshipItem(DocumentResponse):
    """Edge document with optional peer projection.

    When the caller passes ?include=peers, each item carries either:
      - peer: a PeerProjection of the entity at the OTHER end of the edge
      - peer_error_code: 'not_found' (peer is None) — also for a peer in a
        namespace the caller cannot read, which reports like a missing one

    Inactive peers per PoNIF #1 are NOT errors — they are returned as a
    populated peer object with status: 'inactive' so the UI can render them
    dimmed. peer_error_code is reserved for actual resolution failures.
    """

    peer: PeerProjection | None = None
    peer_error_code: str | None = Field(
        default=None,
        description="Set when peer is null: not_found (missing, or in a namespace the caller cannot read)."
    )
    peer_error: str | None = Field(
        default=None,
        description="Optional human-readable peer error message."
    )


class RelationshipListResponse(BaseModel):
    """Response shape for GET /documents/{id}/relationships.

    Backwards-compatible with the prior DocumentListResponse: when
    ?include=peers is absent, items have no peer/peer_error_code/peer_error
    fields populated and the shape is functionally identical.
    """

    items: list[RelationshipItem]
    total: int
    page: int
    page_size: int
    pages: int


# ============================================================================
# Phase 4 — Document-relationship query APIs
# ============================================================================

class TraverseNode(BaseModel):
    """One node in a relationship traversal result.

    Each node is a document discovered during BFS expansion from the
    starting document. `depth` is the number of relationship-document
    hops away from the start, 1 for a direct neighbour; the start itself
    is not listed.
    `path` is the chain of document_ids visited to reach this node,
    starting from the seed doc and excluding it (so a depth-1 node has
    a 1-element path containing only itself).
    """

    document_id: str
    template_id: str
    template_value: str | None = None
    namespace: str
    depth: int = Field(..., ge=1, le=10, description="Hops from the seed (1 = a direct neighbour)")
    via_relationship: str | None = Field(
        default=None,
        description="document_id of the relationship document that was traversed to reach this node. Every node returned has one: the seed document is not listed as a node."
    )
    path: list[str] = Field(
        default_factory=list,
        description="Chain of document_ids from seed (exclusive) to this node (inclusive)."
    )


class TraverseResponse(BaseModel):
    """Response for the /documents/{id}/traverse endpoint."""

    seed_document_id: str
    direction: str  # "outgoing" | "incoming" | "both"
    depth: int
    types_filter: list[str] = Field(
        default_factory=list,
        description="Relationship template values used to constrain traversal; empty = all relationship templates."
    )
    nodes: list[TraverseNode]
    total_nodes: int
    truncated: bool = Field(
        False,
        description=(
            "True when the walk left reachable nodes unread: the node cap was reached "
            "with endpoints left, or a hop's re-reads ran out while endpoints the "
            "caller cannot read took the room. Reaching the requested depth does not set it."
        ),
    )


# ============================================================================
# Document Versions
# ============================================================================

class DocumentVersionSummary(BaseModel):
    """Summary of a document version.

    ``created_at`` is the ENTITY's creation time and is therefore identical on
    every row — it does not tell you when this particular version was written.
    ``updated_at`` does: it is the moment this version row was persisted, which
    is what makes the history a usable audit trail.
    """

    document_id: str
    version: int
    revision: int = Field(
        description=(
            "Token to send as if_match on a PATCH of this document, when this "
            "is its active version; equal to version except on a row "
            "overwritten in place (versioned:false), where it counts the writes"
        ),
    )
    status: DocumentStatus
    created_at: datetime
    created_by: str | None
    updated_at: datetime | None = None
    updated_by: str | None = None


class DocumentVersionResponse(BaseModel):
    """Response containing document version history."""

    identity_hash: str = ""
    current_version: int
    versions: list[DocumentVersionSummary]


# ============================================================================
# Document Query
# ============================================================================

def operator_path_segment(path: str) -> str | None:
    """The first segment of a dotted field path that cannot be a plain path,
    or None when the path is one: a segment MongoDB would read as an operator
    (it starts with ``$``), an empty one (``a..b``, a leading or trailing
    dot), or one holding a NUL byte, which no BSON key can carry (the encoder
    fails, a 500 instead of a refusal)."""
    for segment in path.split("."):
        if segment.startswith("$") or not segment or "\x00" in segment:
            return segment
    return None


def operator_key_in(value: Any) -> str | None:
    """The first ``$``-prefixed key in a filter value, at any depth (inside
    nested objects and list elements), or None when the value is plain data."""
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str) and key.startswith("$"):
                return key
            found = operator_key_in(item)
            if found is not None:
                return found
    elif isinstance(value, list):
        for item in value:
            found = operator_key_in(item)
            if found is not None:
                return found
    return None


def nul_key_in(value: Any) -> str | None:
    """The first key holding a NUL byte in a filter value, at any depth
    (inside nested objects and list elements), or None. No BSON key can carry
    one: the encoder fails, a 500 instead of a refusal. A NUL inside a string
    value is fine, since BSON strings carry their length."""
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str) and "\x00" in key:
                return key
            found = nul_key_in(item)
            if found is not None:
                return found
    elif isinstance(value, list):
        for item in value:
            found = nul_key_in(item)
            if found is not None:
                return found
    return None


class QueryFilter(StrictModel):
    """A filter condition for document queries.

    The field path is free: any ``data.<path>`` or document attribute, declared
    on a template or not. What it cannot be is a MongoDB operator. A segment
    starting with ``$`` (``$where``, ``$expr``, ``data.$x``) would put an
    operator, and with ``$expr`` and ``$function`` server-side JavaScript,
    where a field path goes. An empty segment (``a..b``, a leading or trailing
    dot) and one holding a NUL byte are refused too: neither is a path. A
    value cannot carry operators either: ``operator`` names the only
    comparison applied, so a ``$``-prefixed key anywhere in the value is
    refused, as is a key holding a NUL byte, which no stored key can match. A
    plain object value (``{"city": "Berlin"}``) still matches a sub-document
    exactly.
    """

    field: str = Field(
        ...,
        min_length=1,
        description=(
            "Field path to filter on (e.g., 'data.status', 'template_id'). "
            "No segment may be empty, start with '$' or hold a NUL byte."
        ),
    )
    operator: str = Field(
        default="eq",
        description="Comparison operator: eq, ne, gt, gte, lt, lte, in, nin, exists, regex"
    )
    value: Any = Field(
        ...,
        description=(
            "Value to compare against. An object or list may not contain a key "
            "starting with '$' or holding a NUL byte."
        ),
    )

    @field_validator("field")
    @classmethod
    def _field_is_a_path(cls, field: str) -> str:
        segment = operator_path_segment(field)
        if segment is not None:
            raise ValueError(
                f"filter field {field!r} contains {segment!r}: a field path "
                "segment may not be empty, start with '$' or hold a NUL byte"
            )
        return field

    @field_validator("value")
    @classmethod
    def _value_is_data(cls, value: Any) -> Any:
        key = operator_key_in(value)
        if key is not None:
            raise ValueError(
                f"filter value contains the key {key!r}: a value may not carry "
                "MongoDB operators; use the filter's operator instead"
            )
        key = nul_key_in(value)
        if key is not None:
            raise ValueError(
                f"filter value contains the key {key!r}: a key may not hold a "
                "NUL byte"
            )
        return value


class DocumentQueryRequest(StrictModel):
    """Request for complex document queries."""

    filters: list[QueryFilter] = Field(
        default_factory=list,
        description="Filter conditions (AND logic)"
    )
    template_id: str | None = Field(
        default=None,
        description="Filter by template ID"
    )
    status: DocumentStatus | None = Field(
        DocumentStatus.ACTIVE,
        description="Filter by status (defaults to 'active' — pass null to include all versions)"
    )
    page: int = Field(
        default=1,
        ge=1,
        description="Page number"
    )
    page_size: int = Field(
        default=50,
        ge=1,
        le=1000,
        description="Items per page (max 1000)"
    )
    sort_by: str = Field(
        default="created_at",
        description="Field to sort by"
    )
    sort_order: str = Field(
        default="desc",
        description="Sort order: asc or desc"
    )


class DocumentQueryResponse(BaseModel):
    """Response for document queries."""

    items: list[DocumentResponse]
    total: int
    page: int
    page_size: int
    pages: int
    query: DocumentQueryRequest


# ============================================================================
# Bulk Operations
# ============================================================================
# Canonical models live in wip_auth.bulk_models (CASE-395) — imported at
# the top of this file and re-exported as BulkResponse / BulkResultItem.


class DeleteItem(StrictModel):
    """Item in a bulk delete request."""

    id: str = Field(..., description="ID of entity to delete")
    version: int | None = Field(default=None, description="Specific version to hard-delete (default: all versions). Ignored for soft-delete.")
    force: bool = Field(default=False, description="Delete even if referenced: on file deletion, and on document deletion with hard_delete=true (without hard_delete, rejected with error_code=force_unsupported)")
    hard_delete: bool = Field(default=False, description="Permanently remove (requires namespace deletion_mode='full')")
    updated_by: str | None = Field(
        default=None,
        description=(
            "On a soft delete of a document, a free-text note on who deleted "
            "it, kept as the retired row's actor_note. A hard delete and a file "
            "deletion keep no note, and deleting a document already retired "
            "leaves its note. updated_by is the authenticated caller"
        ),
    )


class ReactivateFileItem(StrictModel):
    """Item in a bulk file-reactivate request."""

    id: str = Field(..., description="ID of the soft-deleted file to bring back (canonical id or synonym)")


class PatchDocumentItem(StrictModel):
    """Item in a bulk PATCH /documents request.

    Applies a JSON Merge Patch (RFC 7396) to the document's `data` (and,
    via `metadata_patch`, to `metadata.custom`) and creates a new version.
    Metadata is non-identity document content: it versions like data but
    never feeds the identity hash. Identity fields and namespace cannot be
    changed via patch.
    """

    document_id: str = Field(
        ...,
        description="Stable document ID (canonical UUID or registered synonym)"
    )
    patch: dict[str, Any] = Field(
        ...,
        description="Partial data following RFC 7396 (JSON Merge Patch). "
                    "Objects are deep-merged, arrays are replaced, null deletes a field. "
                    "Pass {} for a metadata-only patch."
    )
    metadata_patch: dict[str, Any] | None = Field(
        default=None,
        description="Partial metadata.custom following RFC 7396 (JSON Merge Patch), "
                    "merged onto the document's custom metadata. Platform-owned "
                    "metadata (warnings, source_system) cannot be addressed. "
                    "A metadata change creates a new version like any other change."
    )

    @field_validator("metadata_patch")
    @classmethod
    def _metadata_numbers_are_storable(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        return refuse_unstorable_numbers(v, "metadata_patch")
    if_match: int | None = Field(
        default=None,
        description="Expected current revision (the document's `revision`, which "
                    "equals its version except on a versioned:false template, "
                    "where every in-place write moves it on). If provided and "
                    "the document's revision differs, the item fails with "
                    "concurrency_conflict."
    )


# ============================================================================
# Migrate (template-version re-pin)
# ============================================================================

class DocumentMigrateRequest(StrictModel):
    """Request to migrate a cohort of documents from one template version to another.

    Re-pins every active document currently on ``from_version`` to ``to_version``,
    creating a new document version (or overwriting in place for ``versioned: false``
    templates). The migration is **identity-preserving only**: the two template
    versions must declare the same ``identity_fields``. If they differ the identity
    hash would change — that is a *fork* (create new documents), not a migrate, and
    the operation is rejected. The only data transformation applied is field renames
    declared on the target template version (mechanical re-keying to the new field
    names); any other per-document data prep (e.g. PATCH-null a removed field) is the
    app's job, done while the source version is still writable.
    """

    template_id: str = Field(
        ...,
        description="Template to migrate (canonical UUID or registered value/synonym)"
    )
    from_version: int = Field(
        ...,
        description="Source template version the documents are currently pinned to. "
                    "May be inactive (frozen) — migration validates against the target, not the source."
    )
    to_version: int = Field(
        ...,
        description="Target template version to re-pin to. Must be active."
    )
    dry_run: bool = Field(
        default=True,
        description="When true (default), report per-document readiness without writing. "
                    "A dry-run with failed==0 guarantees a successful apply (barring concurrent writes)."
    )


class DocumentMigrateResponse(BulkResponse):
    """Bulk-first migrate result: HTTP 200, with every document's outcome in ``results``.

    Per-item status:
    - ``updated`` — a new version was (apply) or would be (dry_run) pinned to to_version.
    - ``error`` — the document fails to migrate. ``error_code`` says why, for example:
      ``validation_failed`` (details carry the field errors — e.g. a now-removed
      field still present → ``unknown_field``, or a newly-mandatory field missing),
      ``identity_hash_stale`` (the stored identity hash is not the one the
      document's identity produces under to_version; details carry both),
      ``cross_namespace_relationship`` (the re-pinned edge's ``source_ref`` sits in
      another namespace), ``reference_violation`` (a reference the target version
      makes fails a gate; details carry the rule and violations),
      ``registry_error`` or ``dependency_unavailable`` (a service the document's
      validation needed did not answer; ``details`` names it),
      ``concurrency_conflict`` (another write changed or deleted the document
      during the apply), or ``internal_error``.

    A problem with the request itself is answered by the route with a status and
    no ``results``, such as 400 ``invalid_migration``; 404 ``template_not_found``,
    or a ``template_id`` that names no template; 409 ``target_inactive``,
    ``identity_fields_changed``, or a ``template_id`` that names several templates;
    422 when no namespace can be derived from the key; 403 without write permission
    on the cohort's namespace; or 503 when the Registry cannot answer the
    ``template_id`` resolve.

    When ``dry_run`` is true the statuses are PROJECTED — nothing was written.
    """

    dry_run: bool
    template_id: str
    from_version: int
    to_version: int


class TemplateImpactStatsResponse(BaseModel):
    """Live-document counts for template version-change impact analysis.

    Advisory read-only data: how many active documents each template version
    carries, and — for each requested field — how many active documents hold
    a non-empty value there. Consumed by the template create-as-upsert to
    report the consequences of a version event; a field with zero non-empty
    documents is safely droppable via migration.
    """

    template_id: str
    namespace: str
    total_live_docs: int = Field(
        ...,
        description=(
            "Active rows on the template: one per document, except a document "
            "a restore kept with several active versions, counted per row"
        ),
    )
    docs_per_version: dict[str, int] = Field(
        description="Active-document count per template_version (keys are stringified version numbers)"
    )
    field_nonempty_counts: dict[str, int] = Field(
        default_factory=dict,
        description="Per requested field: active documents with a non-empty data.<field> (exists, not null, not empty string)"
    )


class TemplateFacet(BaseModel):
    """One template referenced by a namespace's documents, with its live count."""

    template_id: str
    template_value: str | None = Field(
        default=None,
        description="Denormalized template value carried on the counted documents"
    )
    template_namespace: str | None = Field(
        default=None,
        description=(
            "The template's OWN namespace — may differ from the queried "
            "namespace (shared / cross-namespace templates). None when the "
            "template could not be fetched."
        )
    )
    document_count: int = Field(
        description=(
            "Distinct logical documents (version rows collapse on document_id "
            "before counting) of this template in the queried namespace"
        )
    )


class TemplateFacetsResponse(BaseModel):
    """Answer to: which templates are namespace X's documents instances of?

    A document's namespace is independent of its template's namespace, so
    listing the templates a namespace OWNS cannot answer this — a namespace
    whose documents sit on shared or foreign templates would look empty.
    These facets are grouped from the documents themselves, so every
    reachable template appears, labeled with its true namespace.
    """

    namespace: str
    facets: list[TemplateFacet]


# ============================================================================
# Validation
# ============================================================================

class ValidationError(BaseModel):
    """A validation error."""

    field: str | None = Field(
        default=None,
        description="Field path with the error (e.g., 'data.name')"
    )
    code: str = Field(
        ...,
        description="Error code (e.g., 'required', 'invalid_type', 'invalid_term')"
    )
    message: str = Field(
        ...,
        description="Human-readable error message"
    )
    details: dict[str, Any] | None = Field(
        default=None,
        description="Additional error details"
    )


class ValidationRequest(StrictModel):
    """Request to validate document data without saving."""

    template_id: str = Field(
        ...,
        description="Template ID to validate against"
    )
    namespace: str = Field(
        ...,
        min_length=1,
        description="Namespace for the document"
    )
    data: dict[str, Any] = Field(
        ...,
        description="Document data to validate"
    )


class ValidationResponse(BaseModel):
    """Response from document validation."""

    valid: bool = Field(
        ...,
        description="Whether the document is valid"
    )
    errors: list[ValidationError] = Field(
        default_factory=list,
        description="Validation errors"
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Non-blocking warnings"
    )
    identity_hash: str | None = Field(
        default=None,
        description="Computed identity hash (if valid)"
    )
    template_version: int | None = Field(
        default=None,
        description="Template version used for validation"
    )
    term_references: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Resolved term IDs for term fields (legacy)"
    )
    references: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Resolved references for reference type fields"
    )
    file_references: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Resolved file references for file fields"
    )


# Most items one bulk document request may carry (create, PATCH, delete,
# validate-bulk). A request is held in memory whole while it is processed,
# so an unbounded list is an unbounded allocation; clients send more in
# several requests.
MAX_BULK_ITEMS = 1000


class BulkValidationRequest(StrictModel):
    """Request to validate multiple documents against ONE template.

    Single-template-per-call: every item validates against the same
    `template_id` in the same `namespace`. The dry-run validator has no write
    path, so this is side-effect-free — no documents, versions, or
    identity-hash registrations are created. Mirrors the singular
    ``ValidationRequest`` but takes a list of ``data`` payloads.
    """

    template_id: str = Field(
        ...,
        description="Template ID to validate all items against"
    )
    namespace: str = Field(
        ...,
        min_length=1,
        description="Namespace for the documents"
    )
    template_version: int | None = Field(
        default=None,
        description="Specific template version to validate against (default: latest)"
    )
    items: list[dict[str, Any]] = Field(
        ...,
        max_length=MAX_BULK_ITEMS,
        description=(
            "Document data payloads to validate, each shaped like the singular "
            f"validate `data`; at most {MAX_BULK_ITEMS}"
        ),
    )


class BulkValidationResponse(BaseModel):
    """Per-item validation results, in input order.

    Each element is a full ``ValidationResponse`` — a document being invalid is
    reported via that item's ``valid: false`` + ``errors``, not as a batch-level
    error. An unresolvable template fails the whole request at the endpoint
    (404), since the batch is single-template.
    """

    results: list[ValidationResponse] = Field(
        default_factory=list,
        description="One ValidationResponse per input item, in the same order"
    )


class CandidateValidationRequest(StrictModel):
    """Validate documents against an INLINE candidate template definition.

    The what-if dry-run for schema evolution: nothing is created, cached, or
    registered — the candidate exists only for this call. Provide EITHER
    explicit ``documents`` payloads OR ``sample_template_id`` to validate the
    most recently updated active documents of an existing template.
    """

    namespace: str = Field(
        ...,
        min_length=1,
        description="Namespace context for term/reference resolution"
    )
    template_definition: dict = Field(
        ...,
        description=(
            "The candidate template definition (same shape as a create "
            "request: fields, identity_fields, rules, ...). Reference values "
            "should be canonical IDs or resolvable synonyms."
        )
    )
    documents: list[dict] | None = Field(
        default=None,
        max_length=MAX_BULK_ITEMS,
        description=(
            "Explicit data payloads to validate (mutually exclusive with "
            f"sample_template_id); at most {MAX_BULK_ITEMS}"
        ),
    )
    sample_template_id: str | None = Field(
        default=None,
        description="Existing template whose most recently updated active documents are sampled"
    )
    sample_limit: int = Field(
        default=100,
        ge=1,
        le=500,
        description="Sample size when sample_template_id is used"
    )


class CandidateValidationItem(BaseModel):
    """One document's result against the candidate definition."""

    index: int
    document_id: str | None = Field(
        default=None,
        description="Set for sampled documents; None for explicit payloads"
    )
    validation: ValidationResponse


class CandidateValidationResponse(BaseModel):
    """Aggregate + per-document results of a candidate dry-run."""

    total: int
    valid_count: int
    invalid_count: int
    results: list[CandidateValidationItem] = Field(default_factory=list)


# ============================================================================
# File Management
# ============================================================================

class FileUploadMetadata(StrictModel):
    """Metadata to include with file upload."""

    description: str | None = Field(
        default=None,
        description="Human-readable description of the file"
    )
    tags: list[str] = Field(
        default_factory=list,
        description="Searchable tags"
    )
    category: str | None = Field(
        default=None,
        description="Classification category"
    )
    custom: dict[str, Any] = Field(
        default_factory=dict,
        description="Additional custom metadata fields"
    )
    allowed_templates: list[str] | None = Field(
        default=None,
        description=(
            "Templates whose documents may use this file: each entry names a template "
            "(its value, NS:VALUE, id or a synonym) and is stored as the template's "
            "canonical id; an entry that names no template is refused. None = any template."
        ),
    )


class UpdateFileMetadataRequest(StrictModel):
    """Request to update file metadata."""

    description: str | None = Field(
        default=None,
        description="Human-readable description of the file"
    )
    tags: list[str] | None = Field(
        default=None,
        description="Searchable tags (replaces existing)"
    )
    category: str | None = Field(
        default=None,
        description="Classification category"
    )
    custom: dict[str, Any] | None = Field(
        default=None,
        description="Additional custom metadata fields (merges with existing)"
    )

    @field_validator("custom")
    @classmethod
    def _custom_numbers_are_storable(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        return refuse_unstorable_numbers(v, "custom")
    allowed_templates: list[str] | None = Field(
        default=None,
        description=(
            "Templates whose documents may use this file, named as on upload and "
            "stored as canonical template ids. An empty list removes the restriction; "
            "omit the field to leave it unchanged."
        ),
    )


class UpdateFileItem(UpdateFileMetadataRequest):
    """Item in a bulk file metadata update request — includes the ID."""

    file_id: str = Field(..., description="ID of file to update")


class FileResponse(BaseModel):
    """Response containing a file entity."""

    file_id: str
    namespace: str
    filename: str
    content_type: str
    size_bytes: int
    checksum: str
    storage_key: str
    metadata: FileMetadata
    status: FileStatus
    reference_count: int
    allowed_templates: list[str] | None
    uploaded_at: datetime
    uploaded_by: str | None
    updated_at: datetime | None
    updated_by: str | None

    model_config = ConfigDict(from_attributes=True)


class FileListResponse(BaseModel):
    """Response containing a list of files."""

    items: list[FileResponse]
    total: int
    page: int
    page_size: int
    pages: int


class FileDownloadResponse(BaseModel):
    """Response containing a pre-signed download URL."""

    file_id: str
    filename: str
    content_type: str
    size_bytes: int
    download_url: str
    expires_in: int = Field(
        ...,
        description="URL expiration time in seconds"
    )


class FileIntegrityIssue(BaseModel):
    """A file integrity issue."""

    type: str = Field(
        ...,
        description=(
            "Issue type: orphan_file, missing_storage, broken_reference, or "
            "unreclaimed_file (left inactive when a document hard delete could "
            "not delete its bytes)"
        )
    )
    severity: str = Field(
        ...,
        description="Issue severity: warning, error"
    )
    file_id: str | None = None
    document_id: str | None = None
    field_path: str | None = None
    message: str


class FileIntegrityResponse(BaseModel):
    """Response from file integrity check."""

    status: str = Field(
        ...,
        description=(
            "healthy, warning, error, or incomplete — incomplete when some "
            "stored objects could not be checked and nothing worse was found"
        )
    )
    checked_at: datetime
    summary: dict[str, int] = Field(
        default_factory=dict,
        description=(
            "Count of issues by type, and how much of the object store was "
            "checked: storage_checked, storage_check_failed, storage_not_checked"
        )
    )
    issues: list[FileIntegrityIssue] = Field(
        default_factory=list,
        description="List of integrity issues found"
    )
