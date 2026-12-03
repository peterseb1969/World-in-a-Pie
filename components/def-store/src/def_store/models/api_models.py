"""API request/response models for the Def-Store service."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

# Canonical bulk-response models live in wip_auth.bulk_models (CASE-395).
# Re-exported here under the def-store-facing names so existing callers
# (def_store.api.terms etc.) keep working without re-defining the schema.
from wip_auth.bulk_models import (
    TerminologyTermBulkResponse as BulkResponse,  # noqa: F401
)
from wip_auth.bulk_models import (
    TerminologyTermBulkResultItem as BulkResultItem,  # noqa: F401
)

from .term import TermName, TermTranslation
from .terminology import TerminologyMetadata


class StrictModel(BaseModel):
    """Base for API request models — rejects unknown fields."""
    model_config = ConfigDict(extra='forbid')


# The by-value routes address a terminology value as one URL path segment
# (/terminologies/by-value/<value>), and '%2F' is percent-decoded to '/'
# before routing, so '/' inside a value can never be sent back on that door.
PATH_SPLITTING_CHAR = "/"


def path_splitting_reason(value: str, what: str) -> str:
    return (
        f"{what} {value!r} contains {PATH_SPLITTING_CHAR!r}: the value is one "
        "URL path segment on the by-value routes, and a percent-encoded %2F "
        "is decoded back to '/' before routing — such a value could never be "
        "read back by value"
    )


# =============================================================================
# TERMINOLOGY API MODELS
# =============================================================================

class CreateTerminologyRequest(StrictModel):
    """Request to create a new terminology."""

    value: str = Field(
        ...,
        description="Human-readable value (e.g., 'DOC_STATUS')"
    )
    label: str = Field(
        ...,
        description="Display label"
    )
    description: str | None = Field(
        default=None,
        description="Detailed description"
    )
    terminology_id: str | None = Field(
        default=None,
        description="Pre-assigned terminology ID (for restore/migration — Registry uses as-is instead of generating)"
    )
    namespace: str = Field(
        ...,
        description="Namespace for the terminology"
    )
    case_sensitive: bool = Field(
        default=False,
        description="Whether term values are case-sensitive"
    )
    allow_multiple: bool = Field(
        default=False,
        description="Whether multiple terms can be selected"
    )
    mutable: bool = Field(
        default=False,
        description="Whether terms can be hard-deleted (vs deprecated)"
    )
    unique_names: bool = Field(
        default=False,
        description="Reject (not just warn about) term writes whose names "
                    "collide with another term's value or name"
    )
    metadata: TerminologyMetadata | None = Field(
        default=None,
        description="Additional metadata"
    )
    created_by: str | None = Field(
        default=None,
        description="Ignored: created_by is the authenticated caller. Accepted for compatibility"
    )

    @field_validator("value")
    @classmethod
    def _value_is_addressable(cls, v: str) -> str:
        if PATH_SPLITTING_CHAR in v:
            raise ValueError(path_splitting_reason(v, "Terminology value"))
        return v


class UpdateTerminologyRequest(StrictModel):
    """Request to update an existing terminology."""

    value: str | None = Field(
        default=None,
        description="New value (triggers Registry synonym)"
    )
    label: str | None = Field(
        default=None,
        description="New display label"
    )
    description: str | None = Field(
        default=None,
        description="New description"
    )
    case_sensitive: bool | None = Field(
        default=None,
        description="Update case sensitivity"
    )
    allow_multiple: bool | None = Field(
        default=None,
        description="Update multi-select setting"
    )
    mutable: bool | None = Field(
        default=None,
        description="Update mutability (only allowed when term_count is 0)"
    )
    unique_names: bool | None = Field(
        default=None,
        description="Update name-collision strictness"
    )
    metadata: TerminologyMetadata | None = Field(
        default=None,
        description="Update metadata"
    )
    updated_by: str | None = Field(
        default=None,
        description="Ignored: updated_by is the authenticated caller. Accepted for compatibility"
    )


class TerminologyResponse(BaseModel):
    """Response containing terminology details."""

    terminology_id: str
    namespace: str
    value: str
    label: str
    description: str | None = None
    case_sensitive: bool = False
    allow_multiple: bool = False
    mutable: bool = False
    unique_names: bool = False
    metadata: TerminologyMetadata
    status: str
    term_count: int = 0
    created_at: datetime
    created_by: str | None = None
    updated_at: datetime
    updated_by: str | None = None


class TerminologyListResponse(BaseModel):
    """Response for listing terminologies."""

    items: list[TerminologyResponse]
    total: int
    page: int = 1
    page_size: int = 50
    pages: int = 0


# =============================================================================
# TERM API MODELS
# =============================================================================

class CreateTermRequest(StrictModel):
    """Request to create a new term."""

    value: str = Field(
        ...,
        description="The value stored in documents (unique within terminology)"
    )
    term_id: str | None = Field(
        default=None,
        description="Pre-assigned term ID (for restore/migration — Registry uses as-is instead of generating)"
    )
    names: list[TermName] = Field(
        default_factory=list,
        description="Alternative names that resolve to this term, each with "
                    "optional type, language, source and preferred flag"
    )
    aliases: list[str] = Field(
        default_factory=list,
        description="Legacy shape: plain alternative values. Normalized into "
                    "untyped names on write."
    )
    label: str | None = Field(
        default=None,
        description="Display label for UI. Defaults to value if not provided."
    )
    description: str | None = Field(
        default=None,
        description="Detailed description"
    )
    sort_order: int = Field(
        default=0,
        description="Sort order within terminology"
    )
    parent_term_id: str | None = Field(
        default=None,
        description="Parent term for hierarchical terms: an active term of the "
                    "same terminology, by id or (on this door) by its value"
    )
    translations: list[TermTranslation] = Field(
        default_factory=list,
        description="Legacy shape: per-language labels. Normalized into "
                    "language-bearing names on write."
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Custom metadata"
    )
    created_by: str | None = Field(
        default=None,
        description="User or system creating this term"
    )


class UpdateTermRequest(StrictModel):
    """Request to update an existing term.

    A term's value is not updatable: it is the term's identity, the key the
    Registry registered it under, and the Registry cannot re-key a term
    entry. A changed value is a different term — create it, then deprecate
    the old one with replaced_by_term_id, or merge the old one into it.
    Sending `value` is refused like any other unknown field.
    """

    names: list[TermName] | None = Field(
        default=None,
        description="Replace the full names list. Mutually exclusive with "
                    "the legacy aliases/translations fields."
    )
    aliases: list[str] | None = Field(
        default=None,
        description="Legacy update: replaces the untyped, language-less "
                    "names; typed and language names survive"
    )
    label: str | None = Field(
        default=None,
        description="New display label"
    )
    description: str | None = Field(
        default=None,
        description="New description"
    )
    sort_order: int | None = Field(
        default=None,
        description="New sort order"
    )
    parent_term_id: str | None = Field(
        default=None,
        description="New parent term: an active term of the same terminology, "
                    "never the term itself"
    )
    translations: list[TermTranslation] | None = Field(
        default=None,
        description="Legacy update: replaces the language-bearing, untyped "
                    "names; typed and plain names survive"
    )
    metadata: dict[str, Any] | None = Field(
        default=None,
        description="Update metadata (merged with existing)"
    )
    updated_by: str | None = Field(
        default=None,
        description="User or system updating this term"
    )


class DeprecateTermRequest(StrictModel):
    """Request to deprecate a term."""

    reason: str = Field(
        ...,
        description="Why this term is being deprecated"
    )
    replaced_by_term_id: str | None = Field(
        default=None,
        description="The replacement term: an active term of the same "
                    "terminology, never the term itself"
    )
    updated_by: str | None = Field(
        default=None,
        description="User or system deprecating this term"
    )


class TermResponse(BaseModel):
    """Response containing term details."""

    term_id: str
    namespace: str
    terminology_id: str
    terminology_value: str | None = None
    value: str
    names: list[TermName] = []
    # Derived projections for legacy readers: aliases carries every name's
    # value (all names resolve); translations carries the language-bearing,
    # untyped names. Stored shape is names only.
    aliases: list[str] = []
    label: str | None = None
    description: str | None = None
    sort_order: int = 0
    parent_term_id: str | None = None
    translations: list[TermTranslation] = []
    metadata: dict[str, Any] = {}
    status: str
    deprecated_reason: str | None = None
    replaced_by_term_id: str | None = None
    created_at: datetime
    created_by: str | None = None
    updated_at: datetime
    updated_by: str | None = None


class TermListResponse(BaseModel):
    """Response for listing terms."""

    items: list[TermResponse]
    total: int
    page: int = 1
    page_size: int = 50
    pages: int = 0
    terminology_id: str
    terminology_value: str


# =============================================================================
# BULK OPERATION MODELS
# =============================================================================
# Canonical models live in wip_auth.bulk_models (CASE-395) — imported at
# the top of this file and re-exported as BulkResponse / BulkResultItem.


class UpdateTerminologyItem(UpdateTerminologyRequest):
    """Item in a bulk terminology update request — includes the ID."""

    terminology_id: str = Field(..., description="ID of terminology to update")


class DeleteItem(StrictModel):
    """Item in a bulk delete request."""

    id: str = Field(..., description="ID of entity to delete")
    force: bool = Field(default=False, description="Deactivate a terminology even though active templates reference it, or when that cannot be verified. Does not apply to a permanent delete, nor to terms")
    hard_delete: bool = Field(default=False, description="Permanently remove (requires namespace deletion_mode='full'). A mutable terminology and its terms are removed permanently by any delete, whatever this flag and deletion_mode say")
    updated_by: str | None = Field(default=None, description="User performing deletion")


class UpdateTermItem(UpdateTermRequest):
    """Item in a bulk term update request — includes the ID."""

    term_id: str = Field(..., description="ID of term to update")


class MergeTermsItem(StrictModel):
    """Absorb one term into another of the same terminology."""

    survivor_term_id: str = Field(..., description="The term that remains (UUID, 'ns:terminology:value', or value with ?terminology=)")
    absorbed_term_id: str = Field(..., description="The term absorbed into the survivor; it is deprecated, replaced_by the survivor")
    reason: str | None = Field(default=None, description="Recorded as the absorbed term's deprecation reason")


class DeprecateTermItem(DeprecateTermRequest):
    """Item in a bulk term deprecate request — includes the ID."""

    term_id: str = Field(..., description="ID of term to deprecate")


# =============================================================================
# IMPORT/EXPORT MODELS
# =============================================================================

class ImportTerminologyRequest(StrictModel):
    """Request to import a terminology with terms."""

    terminology: CreateTerminologyRequest
    terms: list[CreateTermRequest] = Field(
        default_factory=list,
        description="Terms to import"
    )
    options: dict[str, Any] = Field(
        default_factory=dict,
        description="Import options (e.g., skip_duplicates, update_existing)"
    )


class ExportTerminologyResponse(BaseModel):
    """Exported terminology with terms."""

    terminology: TerminologyResponse
    terms: list[TermResponse]
    export_date: datetime
    export_format: str


# =============================================================================
# VALIDATION MODELS
# =============================================================================

class ValidateValueRequest(StrictModel):
    """Request to validate a value against a terminology."""

    terminology_id: str = Field(
        ...,
        min_length=1,
        description=(
            "The terminology: its canonical id, value, ns:VALUE or a Registry "
            "synonym, resolved in the request's namespace"
        ),
    )
    value: str = Field(
        ...,
        description="Value to validate"
    )


class TermMatchCandidate(BaseModel):
    """One bearer of an ambiguous value or name."""

    term: TermResponse
    matched_name: TermName | None = Field(
        default=None,
        description="The name on this term that matched the submitted value; "
                    "null when the term's own value matched"
    )


class ValidateValueResponse(BaseModel):
    """Response for value validation."""

    valid: bool
    terminology_id: str
    terminology_value: str
    value: str
    matched_term: TermResponse | None = None
    matched_via: str | None = Field(
        default=None,
        description="How the match was made: 'value' or 'alias'"
    )
    matched_name: TermName | None = Field(
        default=None,
        description="The exact name that matched (set when matched_via='alias'), "
                    "with its type and language"
    )
    matches: int = Field(
        default=0,
        description="How many distinct terms bear the submitted value. More "
                    "than 1 means it is ambiguous and matched_term is merely "
                    "the first bearer in storage order. A value match is "
                    "ambiguous only in a case-insensitive terminology that "
                    "holds case variants written before writes compared "
                    "values case-insensitively."
    )
    candidates: list[TermMatchCandidate] = Field(
        default_factory=list,
        description="Every bearer of the value or name, populated when matches > 1"
    )
    suggestion: TermResponse | None = Field(
        default=None,
        description="Suggested term if value is close but not exact"
    )
    error: str | None = None
    error_code: str | None = Field(
        default=None,
        description="Why the value is not valid, for callers to branch on: term_not_found "
                    "(no active term bears it), not_found (no such terminology), "
                    "ambiguous_terminology (the terminology value names several), "
                    "invalid_request (no namespace to resolve the identifier in: "
                    "pass namespace or write ns:VALUE). Every one of these is "
                    "answered the same way on /validate and /validate/bulk.",
    )


class BulkValidateRequest(StrictModel):
    """Request to validate multiple values."""

    items: list[ValidateValueRequest]


class BulkValidateResponse(BaseModel):
    """Response for bulk validation."""

    results: list[ValidateValueResponse]
    total: int
    valid_count: int
    invalid_count: int


# =============================================================================
# AUDIT LOG MODELS
# =============================================================================

class AuditLogEntry(BaseModel):
    """A single audit log entry."""

    namespace: str = Field(..., description="Namespace the change was recorded in")
    term_id: str = Field(..., description="The term changed; equals terminology_id on a terminology-level entry")
    terminology_id: str
    action: str = Field(
        ...,
        description="Type of change: created, updated, deprecated, deleted, restored, merged"
    )
    changed_at: datetime
    changed_by: str | None = None
    changed_fields: list[str] = []
    previous_values: dict[str, Any] = {}
    new_values: dict[str, Any] = {}
    comment: str | None = None


class AuditLogResponse(BaseModel):
    """Response for audit log queries."""

    items: list[AuditLogEntry]
    total: int
    page: int = 1
    page_size: int = 50


# =============================================================================
# ONTOLOGY / TERM-RELATION MODELS
# =============================================================================

class CreateTermRelationRequest(StrictModel):
    """Request to create a typed relation between two terms."""

    source_term_id: str = Field(
        ...,
        description="The subject term: canonical UUID, fully qualified "
                    "'ns:terminology:value', or — with source_terminology "
                    "set — the OPAQUE raw term value (never colon-parsed). "
                    "The ambiguous 2-part 'TERMINOLOGY:VALUE' shorthand is "
                    "rejected."
    )
    target_term_id: str = Field(
        ...,
        description="The object term; same accepted forms as "
                    "source_term_id, scoped by target_terminology."
    )
    source_terminology: str | None = Field(
        default=None,
        description="Terminology scoping a value-form source_term_id. When "
                    "set, source_term_id is treated as the raw value — "
                    "required for values that themselves contain ':' (OBO "
                    "ids like GO:0000278). Per-item because a relation's "
                    "two endpoints may live in different terminologies."
    )
    target_terminology: str | None = Field(
        default=None,
        description="Terminology scoping a value-form target_term_id (see "
                    "source_terminology)."
    )
    relation_type: str = Field(
        ...,
        description="Relation type value (e.g., 'is_a', 'part_of')"
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Provenance, confidence, OWL axioms"
    )
    created_by: str | None = Field(
        default=None,
        description="User or system creating this relation"
    )


class DeleteTermRelationRequest(StrictModel):
    """Request to delete a specific term relation."""

    source_term_id: str = Field(
        ...,
        description="The subject term: canonical UUID, fully qualified "
                    "'ns:terminology:value', or — with source_terminology "
                    "set — the OPAQUE raw term value. The ambiguous 2-part "
                    "'TERMINOLOGY:VALUE' shorthand is rejected."
    )
    target_term_id: str = Field(
        ...,
        description="The object term; same accepted forms as "
                    "source_term_id, scoped by target_terminology."
    )
    source_terminology: str | None = Field(
        default=None,
        description="Terminology scoping a value-form source_term_id (raw "
                    "value, never colon-parsed)."
    )
    target_terminology: str | None = Field(
        default=None,
        description="Terminology scoping a value-form target_term_id."
    )
    relation_type: str = Field(..., description="Relation type value")
    hard_delete: bool = Field(default=False, description="Permanently remove (requires namespace deletion_mode='full')")


class TermRelationResponse(BaseModel):
    """Response containing a single term relation."""

    namespace: str
    source_term_id: str
    target_term_id: str
    relation_type: str
    relation_value: str | None = None
    source_terminology_id: str | None = None
    target_terminology_id: str | None = None
    source_term_value: str | None = None
    source_term_label: str | None = None
    target_term_value: str | None = None
    target_term_label: str | None = None
    metadata: dict[str, Any] = {}
    status: str
    created_at: datetime
    created_by: str | None = None


class TermRelationListResponse(BaseModel):
    """Response for listing term relations."""

    items: list[TermRelationResponse]
    total: int
    page: int = 1
    page_size: int = 50
    pages: int = 0


class TraversalNode(BaseModel):
    """A single node in a traversal result."""

    term_id: str
    value: str | None = None
    terminology_id: str | None = None
    depth: int
    path: list[str]


class TraversalResponse(BaseModel):
    """Response for ancestor/descendant traversal queries."""

    term_id: str
    relation_type: str
    direction: str  # "ancestors" or "descendants"
    nodes: list[TraversalNode]
    total: int
    max_depth_reached: bool = Field(
        default=False,
        description="True when the depth limit cut the traversal short: a further level would have added nodes",
    )
    truncated: bool = Field(
        default=False,
        description="True when the traversal stopped at its node limit (10 000) before reaching every node",
    )
