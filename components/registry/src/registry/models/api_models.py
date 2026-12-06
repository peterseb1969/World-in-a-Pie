"""API request and response models for the Registry service."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .entry import SourceInfo, Synonym
from .id_algorithm import IdConfigWrite

# Per-item results keep their reason statuses (already_exists, not_found,
# forbidden, ...) — callers branch on them by value. An item whose status is
# "error" also names a machine-readable error_code, the same vocabulary the
# other services' bulk results use, so no caller has to match the message.
ITEM_ERROR_CODE_DESCRIPTION = (
    "Machine-readable error code, set on every item whose status is 'error' "
    "(e.g. not_found, forbidden, already_exists, invalid_state, "
    "invalid_request, validation_failed, internal_error). Branch on it, not "
    "on the message."
)
ITEM_ERROR_DETAILS_DESCRIPTION = (
    "Structured details of an error, e.g. the rule that failed (details.rule)."
)


class StrictModel(BaseModel):
    """Base for API request models — rejects unknown fields."""
    model_config = ConfigDict(extra='forbid')


# =============================================================================
# Namespace API Models
# =============================================================================

class NamespaceCreate(StrictModel):
    """Request model for creating a user-facing namespace."""

    prefix: str = Field(..., description="Unique prefix (e.g., 'dev', 'staging', 'prod')")
    description: str = Field(default="", description="Human-readable description")
    isolation_mode: Literal["open", "strict"] = Field(
        default="open",
        description=(
            "Outbound references. 'open' may reference any namespace; "
            "'strict' only itself and allowed_external_refs"
        ),
    )
    allowed_external_refs: list[str] = Field(
        default_factory=list,
        description="For strict mode, the other namespaces this namespace may reference"
    )
    inbound_references: Literal["closed", "open"] = Field(
        default="closed",
        description=(
            "Inbound references. 'closed' accepts a reference from another "
            "namespace only when the writing key can read this one; 'open' "
            "accepts it from any writer unless the namespace is locked for "
            "deletion. 'wip' is always open."
        ),
    )
    id_config: IdConfigWrite | None = Field(
        default=None,
        description="Per-entity-type ID algorithm config. Defaults to UUID7 for all."
    )
    deletion_mode: Literal["retain", "full"] = Field(
        default="retain",
        description="'retain' = soft-delete only; 'full' = allows hard-delete and namespace deletion"
    )
    created_by: str | None = Field(
        default=None,
        description="A free-text note on who created it, kept as actor_note; created_by is the authenticated caller",
    )


class NamespaceUpdate(StrictModel):
    """Request model for updating a user-facing namespace."""

    description: str | None = None
    isolation_mode: Literal["open", "strict"] | None = None
    allowed_external_refs: list[str] | None = None
    inbound_references: Literal["closed", "open"] | None = None
    # Validated in the handler, not here: a value re-sent exactly as stored
    # is accepted even if it predates validation (validate_id_config_write).
    id_config: dict[str, Any] | None = None
    deletion_mode: Literal["retain", "full"] | None = Field(
        default=None,
        description="'retain' = soft-delete only; 'full' = allows hard-delete and namespace deletion"
    )
    confirm_enable_deletion: bool | None = Field(
        default=None,
        description=(
            "Required when flipping deletion_mode from 'retain' to 'full' on an "
            "existing namespace. Mirrors the safety guard on the narrow PATCH route."
        ),
    )
    namespace_id: str | None = Field(
        default=None,
        description=(
            "Platform admins only, and only honoured when the call creates the "
            "namespace: the id of the namespace an ID-preserving restore or "
            "import re-creates, from its archive. It is adopted unless a live "
            "namespace holds it (then a new id, and a warning); onto a name "
            "reserved here under another id the create is refused (409). Such a "
            "create takes the body's id_config as the archive stored it, without "
            "re-validating its fields; its prefixes must still be free on this "
            "install (409 if another namespace holds one). On an existing "
            "namespace it is not applied: a namespace keeps its id."
        ),
    )
    updated_by: str | None = Field(
        default=None,
        description=(
            "A free-text note on who made the change, kept as actor_note; "
            "created_by / updated_by are the authenticated caller"
        ),
    )


class NamespaceResponse(BaseModel):
    """Response model for a user-facing namespace."""

    prefix: str
    namespace_id: str | None = Field(
        default=None,
        description=(
            "The namespace's identity (UUID7): the same namespace keeps it across "
            "an ID-preserving restore; a namespace deleted and created again under "
            "its name has a new one"
        ),
    )
    description: str
    isolation_mode: str
    allowed_external_refs: list[str]
    inbound_references: str = "closed"
    id_config: dict[str, Any]
    deletion_mode: str = "retain"
    status: str
    created_at: datetime
    created_by: str | None = Field(description="The authenticated caller who created the namespace")
    updated_at: datetime
    updated_by: str | None = Field(description="The authenticated caller who last changed the namespace")
    actor_note: str | None = Field(
        default=None,
        description=(
            "Free text the caller sent with the write that last set created_by "
            "or updated_by (created_by, updated_by, archived_by, restored_by)"
        ),
    )
    activated_orphan_grants: list[str] = Field(
        default_factory=list,
        description=(
            "Set by a create only: the orphaned grants made for this namespace "
            "(its namespace_id) that became effective, as "
            "'namespace/subject_type:subject'. Empty otherwise."
        ),
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Set by a create only: e.g. an archived namespace_id that could not be adopted",
    )


class NamespaceStatsResponse(BaseModel):
    """Response model for namespace with entity counts."""

    prefix: str
    description: str
    isolation_mode: str
    inbound_references: str = "closed"
    deletion_mode: str = "retain"
    status: str
    entity_counts: dict[str, int] = Field(
        default_factory=dict,
        description="Map of entity_type to entry count"
    )


# =============================================================================
# Browse API Models
# =============================================================================

class BrowseEntryItem(BaseModel):
    """A single entry in the browse response."""

    entry_id: str
    namespace: str
    entity_type: str
    primary_composite_key: dict[str, Any]
    synonyms_count: int
    status: str
    created_at: datetime
    created_by: str | None = None
    updated_at: datetime


class BrowseEntriesResponse(BaseModel):
    """Response model for browsing registry entries."""

    items: list[BrowseEntryItem]
    total: int
    page: int
    page_size: int
    pages: int = 0


# =============================================================================
# Registration API Models
# =============================================================================

class RegisterKeyItem(StrictModel):
    """Request model for registering a composite key (reserve + activate in one step)."""

    namespace: str = Field(..., description="Namespace")
    entity_type: str = Field(..., description="Entity type")
    entry_id: str | None = Field(default=None, description="Client-provided ID (if not provided, registry generates one)")
    composite_key: dict[str, Any] = Field(default_factory=dict, description="Composite key values (empty = no dedup, always generates new ID)")
    identity_values: dict[str, Any] | None = Field(
        default=None,
        description="The identity-hash feed. Registry computes identity_hash "
                    "from these values and injects it into composite_key. No "
                    "synonym is created from them. Under resolved-referent "
                    "identity the caller sends resolved referent IDs here, never "
                    "submitted spellings."
    )
    synonym_values: dict[str, Any] | None = Field(
        default=None,
        description="The qualified key-value pairs to mint the identity-values "
                    "synonym from. Document-store sends the identity_values "
                    "qualified by the template ('@template': <template value>), so "
                    "the same values under two templates are two synonyms; a term "
                    "or reference identity field holds its resolved canonical ID, "
                    "never the submitted spelling. Absent = no identity-values "
                    "synonym. Ignored without identity_values; ignored when "
                    "skip_identity_value_synonym. Keys starting with '@' are "
                    "reserved for system-generated synonyms."
    )
    skip_identity_value_synonym: bool = Field(
        default=False,
        description="Still compute/inject identity_hash from "
                    "identity_values, but do NOT create the identity-values synonym. "
                    "Set by document-store for relationship/edge types, whose "
                    "identity_values {source_ref, target_ref} omit the template "
                    "and would collide across edge types between the same pair."
    )
    source_info: SourceInfo | None = Field(default=None, description="Source system info")
    created_by: str | None = Field(
        default=None,
        description=(
            "A free-text note on who created it, kept as the entry's actor_note; "
            "created_by is the authenticated caller"
        ),
    )
    metadata: dict[str, Any] = Field(default_factory=dict)


class RekeyIdentityItem(StrictModel):
    """One document entry whose composite key moves to a new identity hash.

    The identity-migration leg: the hash representation changed (resolved-
    referent feed), the entity did not. The entry keeps its ID and synonyms;
    only the primary composite key's identity_hash member (and therefore the
    key hash) is rewritten. An entry that was merged into another claims
    nothing: its recorded key moves and its own hash stays empty. When its
    survivor holds a copy of that identity, the copy moves to the new key
    along with the claim on it; when no survivor is found or the survivor
    holds no copy, only the recorded key moves.
    """

    entry_id: str = Field(..., description="The document entry to re-key")
    identity_hash: str = Field(..., description="The new identity hash")


class RekeyIdentityResponse(BaseModel):
    """Per-item result of a re-key operation."""

    index: int
    entry_id: str
    status: str  # rekeyed, unchanged, not_found, conflict, error
    error: str | None = None
    error_code: str | None = Field(default=None, description=ITEM_ERROR_CODE_DESCRIPTION)
    details: dict[str, Any] | None = Field(default=None, description=ITEM_ERROR_DETAILS_DESCRIPTION)


class RekeyIdentityBulkResponse(BaseModel):
    """Response model for bulk identity re-keying."""

    results: list[RekeyIdentityResponse]
    total: int
    succeeded: int
    failed: int


class ReplaceIdentitySynonymItem(StrictModel):
    """One document entry whose identity-values synonym is rewritten.

    The synonym document-store mints from a document's identity values,
    ``{"@template": <template value>, <identity field>: <value>, …}``, holds
    the resolved canonical id for a term or reference identity field. An entry
    written before that holds the submitted spelling instead; this replaces it.
    """

    entry_id: str = Field(..., description="The document entry")
    synonym_values: dict[str, Any] = Field(
        ...,
        description="The new identity-values synonym: '@template' with the "
                    "template value, and each identity field with the value "
                    "that feeds the identity hash (a term or reference field's "
                    "resolved canonical id)",
    )
    resolved_keys: list[str] = Field(
        ...,
        description="The keys of synonym_values that hold a resolved referent "
                    "id (the term and reference identity fields). The synonym "
                    "replaced is the entry's own: same key set, and the same "
                    "value at every other key. A merged-in copy carrying "
                    "another document's values stays.",
    )


class ReplaceIdentitySynonymResponse(BaseModel):
    """Per-item result of an identity-synonym replacement."""

    index: int
    entry_id: str
    status: str  # replaced, unchanged, skipped, not_found, conflict, error
    error: str | None = None
    error_code: str | None = Field(default=None, description=ITEM_ERROR_CODE_DESCRIPTION)
    details: dict[str, Any] | None = Field(default=None, description=ITEM_ERROR_DETAILS_DESCRIPTION)


class ReplaceIdentitySynonymBulkResponse(BaseModel):
    """Response model for bulk identity-synonym replacement."""

    results: list[ReplaceIdentitySynonymResponse]
    total: int
    succeeded: int
    failed: int


class RegisterKeyResponse(BaseModel):
    """Response model for a registration operation."""

    index: int
    status: str  # created, already_exists, error
    registry_id: str | None = None
    namespace: str | None = None
    entity_type: str | None = None
    identity_hash: str | None = None
    error: str | None = None
    error_code: str | None = Field(default=None, description=ITEM_ERROR_CODE_DESCRIPTION)
    details: dict[str, Any] | None = Field(default=None, description=ITEM_ERROR_DETAILS_DESCRIPTION)


class RegisterBulkResponse(BaseModel):
    """Response model for bulk registration."""

    results: list[RegisterKeyResponse]
    total: int
    created: int
    already_exists: int
    errors: int
    timing: dict[str, float] | None = Field(
        default=None,
        description="Server-side time per phase of the request, in milliseconds.",
    )


# =============================================================================
# Provision API Models (Registry generates IDs)
# =============================================================================

class ProvisionRequest(StrictModel):
    """Request model for provisioning IDs (registry generates them)."""

    namespace: str = Field(..., description="Namespace")
    entity_type: str = Field(..., description="Entity type")
    count: int = Field(default=1, description="Number of IDs to provision", ge=1, le=1000)
    composite_keys: list[dict[str, Any]] | None = Field(
        default=None,
        description=(
            "Optional composite keys to associate with provisioned IDs: one "
            "per ID, in order (exactly `count` of them)"
        ),
    )
    defer_claim: bool = Field(
        default=False,
        description="Reserve the IDs WITHOUT claiming their composite keys — the "
                    "claim is committed at activation instead. Used by a fresh "
                    "restore, where an id-valued-identity document's final "
                    "identity_hash is not known until every referenced id has "
                    "been minted; deferring lets all ids be reserved first "
                    "(defusing circular references) and the correct key claimed "
                    "at activation. Default False = claim at provision.",
    )
    created_by: str | None = Field(
        default=None,
        description=(
            "A free-text note on who created it, kept as the entry's actor_note; "
            "created_by is the authenticated caller"
        ),
    )

    @model_validator(mode="after")
    def _one_key_per_id(self) -> "ProvisionRequest":
        if self.composite_keys is not None and len(self.composite_keys) != self.count:
            raise ValueError(
                f"composite_keys has {len(self.composite_keys)} keys for count={self.count}: "
                "give one key per ID, or none"
            )
        return self


class ProvisionedId(BaseModel):
    """A single provisioned (reserved) ID."""

    entry_id: str
    status: str = "reserved"


class ProvisionResponse(BaseModel):
    """Response model for ID provisioning."""

    namespace: str
    entity_type: str
    ids: list[ProvisionedId]
    total: int


# =============================================================================
# Reserve API Models (Client provides IDs)
# =============================================================================

class ReserveItem(StrictModel):
    """Request model for reserving a client-provided ID."""

    entry_id: str = Field(..., description="Client-provided ID")
    namespace: str = Field(..., description="Namespace")
    entity_type: str = Field(..., description="Entity type")
    composite_key: dict[str, Any] | None = Field(default=None, description="Composite key values")
    created_by: str | None = Field(
        default=None,
        description=(
            "A free-text note on who created it, kept as the entry's actor_note; "
            "created_by is the authenticated caller"
        ),
    )


class ReserveItemResponse(BaseModel):
    """Response for a single reserve operation."""

    index: int
    status: str  # reserved, already_exists, invalid_format, error
    entry_id: str | None = None
    error: str | None = None
    error_code: str | None = Field(default=None, description=ITEM_ERROR_CODE_DESCRIPTION)
    details: dict[str, Any] | None = Field(default=None, description=ITEM_ERROR_DETAILS_DESCRIPTION)


class AdvanceCountersItem(StrictModel):
    """An entry ID written without the Registry minting it."""

    entry_id: str = Field(..., description="An entry ID written to the install")


class AdvanceCountersItemResponse(BaseModel):
    """Whether an ID numbers a prefixed sequence.

    status: ``advanced`` — it does, and that prefix's counter (``prefix``) is
    now at least its number, so the prefix never mints it; ``skipped`` — it
    numbers no prefixed sequence (``rule`` ``not_prefixed``), or its number is
    beyond the range a counter mints (``rule`` ``beyond_sequence_range``), so
    no mint can reach it.
    """

    index: int
    status: str  # advanced, skipped
    entry_id: str
    prefix: str | None = Field(default=None, description="The prefix whose counter was raised (advanced)")
    rule: str | None = Field(default=None, description="Why the id was skipped: not_prefixed or beyond_sequence_range")


class AdvanceCountersBulkResponse(BaseModel):
    """Response model for advancing prefix counters."""

    results: list[AdvanceCountersItemResponse]
    total: int
    advanced: int
    skipped: int


class ReserveBulkResponse(BaseModel):
    """Response model for bulk reservation."""

    results: list[ReserveItemResponse]
    total: int
    reserved: int
    errors: int


# =============================================================================
# Activate API Models
# =============================================================================

class ActivateSynonym(StrictModel):
    """A synonym carried on an activation item."""

    synonym_namespace: str | None = Field(
        default=None, description="Must be the entry's namespace, or omitted.",
    )
    synonym_entity_type: str | None = Field(
        default=None, description="Must be the entry's entity type, or omitted.",
    )
    synonym_composite_key: dict[str, Any] = Field(..., description="Composite key for the synonym")
    synonym_source_info: SourceInfo | None = Field(default=None, description="Source info for synonym")
    created_by: str | None = Field(
        default=None,
        description=(
            "Accepted and not stored: the synonym's created_by is the authenticated "
            "caller. Activation stamps the entry's updated_by with the caller and "
            "clears its actor_note, as any change that sends no text does"
        ),
    )


class ActivateItem(StrictModel):
    """Request model for activating a reserved entry."""

    entry_id: str = Field(..., description="ID to activate")
    composite_key: dict[str, Any] | None = Field(
        default=None,
        description="Final composite key to set on the entry and CLAIM at "
                    "activation (the deferred-claim counterpart of "
                    "provision's defer_claim). When provided, the entry's "
                    "primary_composite_key is set to this and claimed here — a "
                    "collision fails the item loudly rather than duplicating an "
                    "identity. When omitted, activation only flips status (the "
                    "key was already claimed at provision).",
    )
    synonyms: list[ActivateSynonym] | None = Field(
        default=None,
        description="Synonyms to give the entry as it activates, claimed "
                    "together with the final composite key and written in the "
                    "same update. Only with composite_key. Each takes the "
                    "entry's namespace and entity type; a synonym scoped "
                    "elsewhere fails the item (synonym_scope_mismatch).",
    )

    @model_validator(mode="after")
    def _synonyms_need_a_key(self) -> "ActivateItem":
        if self.synonyms and self.composite_key is None:
            raise ValueError("synonyms can only be given with composite_key")
        return self


class ActivateItemResponse(BaseModel):
    """Response for a single activate operation."""

    index: int
    status: str  # activated, not_found, already_active, error
    entry_id: str | None = None
    error: str | None = None
    error_code: str | None = Field(default=None, description=ITEM_ERROR_CODE_DESCRIPTION)
    details: dict[str, Any] | None = Field(default=None, description=ITEM_ERROR_DETAILS_DESCRIPTION)


class ActivateBulkResponse(BaseModel):
    """Response model for bulk activation."""

    results: list[ActivateItemResponse]
    total: int
    activated: int
    errors: int


# =============================================================================
# Synonym API Models
# =============================================================================

class AddSynonymItem(StrictModel):
    """Request model for adding a synonym to an existing entry."""

    target_id: str = Field(..., description="ID of target entry")
    synonym_namespace: str | None = Field(
        default=None,
        description="Deprecated: a synonym lives in its entry's namespace. Omit it; "
                    "if sent, it must equal the entry's namespace.",
    )
    synonym_entity_type: str | None = Field(
        default=None,
        description="Deprecated: a synonym has its entry's entity type. Omit it; "
                    "if sent, it must equal the entry's entity type.",
    )
    synonym_composite_key: dict[str, Any] = Field(..., description="Composite key for the synonym")
    synonym_source_info: SourceInfo | None = Field(default=None, description="Source info for synonym")
    created_by: str | None = Field(
        default=None,
        description=(
            "A free-text note on who created it, kept as the entry's actor_note; "
            "created_by is the authenticated caller"
        ),
    )


class AddSynonymResponse(BaseModel):
    """Response model for adding a synonym."""

    index: int
    status: str  # added, already_exists, target_not_found, forbidden, error
    registry_id: str | None = None
    error: str | None = None
    error_code: str | None = Field(default=None, description=ITEM_ERROR_CODE_DESCRIPTION)
    details: dict[str, Any] | None = Field(default=None, description=ITEM_ERROR_DETAILS_DESCRIPTION)


class RemoveSynonymItem(StrictModel):
    """Request model for removing a synonym from an entry."""

    target_id: str = Field(..., description="ID of target entry")
    synonym_namespace: str | None = Field(
        default=None, description="Namespace of the synonym to remove (default: the entry's)",
    )
    synonym_entity_type: str | None = Field(
        default=None, description="Entity type of the synonym to remove (default: the entry's)",
    )
    synonym_composite_key: dict[str, Any] = Field(..., description="Composite key of synonym to remove")
    updated_by: str | None = Field(
        default=None,
        description=(
            "A free-text note on who made the change, kept as the entry's "
            "actor_note; the entry's updated_by is the authenticated caller"
        ),
    )


class RemoveSynonymResponse(BaseModel):
    """Response model for removing a synonym."""

    index: int
    status: str  # removed, not_found, forbidden, error
    registry_id: str | None = None
    error: str | None = None
    error_code: str | None = Field(default=None, description=ITEM_ERROR_CODE_DESCRIPTION)
    details: dict[str, Any] | None = Field(default=None, description=ITEM_ERROR_DETAILS_DESCRIPTION)


# =============================================================================
# Merge API Models
# =============================================================================

class MergeItem(StrictModel):
    """Request model for merging two entries."""

    preferred_id: str
    deprecated_id: str
    updated_by: str | None = Field(
        default=None,
        description=(
            "A free-text note on who made the change, kept as the entry's "
            "actor_note; the entry's updated_by is the authenticated caller"
        ),
    )
    owner_merge: bool = Field(
        default=False,
        description=(
            "Set by the service that owns the entries' objects when it merges "
            "them as part of its own merge operation. Term entries can only be "
            "merged this way (def-store's POST /api/def-store/terms/merge), "
            "because a Registry-only merge leaves the absorbed term active in "
            "def-store and its value still resolving to it. Honored ONLY for "
            "privileged callers (wip-admins / wip-services)."
        ),
    )


class MergeResponse(BaseModel):
    """Response model for a merge operation."""

    index: int
    status: str  # merged, preferred_not_found, deprecated_not_found, forbidden, error
    preferred_id: str | None = None
    deprecated_id: str | None = None
    error: str | None = None
    error_code: str | None = Field(default=None, description=ITEM_ERROR_CODE_DESCRIPTION)
    details: dict[str, Any] | None = Field(default=None, description=ITEM_ERROR_DETAILS_DESCRIPTION)


# =============================================================================
# Lookup API Models
# =============================================================================

class LookupByIdItem(StrictModel):
    """Request model for looking up by ID."""

    entry_id: str = Field(..., description="The entry ID to look up")
    namespace: str | None = Field(default=None, description="Namespace filter")
    entity_type: str | None = Field(default=None, description="Entity type filter")


class LookupByKeyItem(StrictModel):
    """Request model for looking up by composite key."""

    namespace: str = Field(..., description="Namespace to search in")
    entity_type: str = Field(..., description="Entity type to search in")
    composite_key: dict[str, Any] = Field(..., description="Composite key to look up")
    search_synonyms: bool = Field(default=True, description="Also search in synonyms")


class LookupResponse(BaseModel):
    """Response model for lookups."""

    index: int
    status: str  # found, not_found, ambiguous, error

    entry_id: str | None = None
    namespace: str | None = None
    entity_type: str | None = None

    matched_namespace: str | None = None
    matched_entity_type: str | None = None
    matched_composite_key: dict[str, Any] | None = None

    synonyms: list[Synonym] = Field(default_factory=list)

    matched_via: str | None = Field(
        default=None,
        description="How the match was found: entry_id or composite_key_value"
    )

    source_info: SourceInfo | None = Field(
        default=None,
        description="The entry's stored source details, as data: the Registry never requests endpoint_url itself",
    )

    candidates: list["LookupCandidate"] = Field(
        default_factory=list,
        description="When status is ambiguous: the entries the value resolves to (up to 10)",
    )

    error: str | None = None
    error_code: str | None = Field(default=None, description=ITEM_ERROR_CODE_DESCRIPTION)
    details: dict[str, Any] | None = Field(default=None, description=ITEM_ERROR_DETAILS_DESCRIPTION)


class LookupCandidatesItem(StrictModel):
    """Request model for listing every entry a value resolves to."""

    value: str = Field(..., description="An entry ID, or a value carried by an entry's keys")
    namespace: str | None = Field(default=None, description="Namespace filter")
    entity_type: str | None = Field(default=None, description="Entity type filter")
    template_ids: list[str] | None = Field(
        default=None, max_length=100,
        description=(
            "Only entries whose primary key names one of these template ids (documents): "
            "the value is matched, counted and limited among them. An exact entry ID is "
            "answered unfiltered."
        ),
    )
    limit: int = Field(default=20, ge=1, le=100, description="Most candidates returned")


class LookupCandidate(BaseModel):
    """One entry a value resolves to, with the key that carried it."""

    entry_id: str
    namespace: str
    entity_type: str
    matched_via: str = Field(description="entry_id | primary_key | synonym")
    matched_composite_key: dict[str, Any] | None = Field(
        default=None, description="The key whose value matched — the qualifier",
    )


LookupResponse.model_rebuild()


class LookupCandidatesResponse(BaseModel):
    """Every entry one value resolves to — never an arbitrary pick."""

    index: int
    status: str  # found, not_found, error
    total: int = 0
    truncated: bool = False
    candidates: list[LookupCandidate] = Field(default_factory=list)
    error: str | None = None
    error_code: str | None = Field(default=None, description=ITEM_ERROR_CODE_DESCRIPTION)
    details: dict[str, Any] | None = Field(default=None, description=ITEM_ERROR_DETAILS_DESCRIPTION)


class BulkLookupCandidatesResponse(BaseModel):
    """Wrapped response for bulk candidate lookups."""

    results: list[LookupCandidatesResponse]
    total: int
    found: int
    not_found: int
    errors: int


class LookupBulkResponse(BaseModel):
    """Response model for bulk lookups."""

    results: list[LookupResponse]
    total: int
    found: int
    not_found: int
    ambiguous: int = 0
    errors: int


class ExportEntriesRequest(StrictModel):
    """Request model for the raw-entries export (backup/export tooling)."""

    entry_ids: list[str] = Field(
        ...,
        min_length=1,
        max_length=500,
        description="Entry ids to export (batch, max 500 per call)"
    )


class ExportEntryItem(BaseModel):
    """One entry in the raw export response."""

    index: int
    entry_id: str
    status: str = Field(description="found | not_found | forbidden")
    entry: dict[str, Any] | None = Field(
        default=None,
        description="The FULL raw registry entry row (hash, synonyms, "
                    "search_values, source_info, timestamps, status) when found"
    )


class ExportEntriesResponse(BaseModel):
    """Response model for the raw-entries export."""

    results: list[ExportEntryItem]
    total: int
    found: int
    not_found: int
    forbidden: int


# =============================================================================
# Resolve API Models (synonym resolution)
# =============================================================================

class ResolveItem(StrictModel):
    """Request model for resolving a synonym or canonical ID to an entry ID.

    Provide either ``composite_key`` (synonym resolution) or ``entry_id``
    (canonical ID verification). If both are given, ``entry_id`` is tried first.
    ``entity_type``, when given, restricts both: an id of another type is not
    found, and resolution falls through to the composite key.
    """

    composite_key: dict[str, Any] | None = Field(default=None, description="Synonym composite key to resolve")
    entry_id: str | None = Field(default=None, description="Canonical entry ID to verify")
    namespace: str | None = Field(default=None, description="Namespace filter for composite key resolution")
    entity_type: str | None = Field(
        default=None,
        description="Entity type filter (plural, e.g. templates): applied to canonical-ID "
        "verification and to composite key resolution",
    )
    include_statuses: list[str] | None = Field(default=None, description="Status filter. Default: active only.")


class ResolveResponse(BaseModel):
    """Response model for a single resolve result."""

    index: int
    status: str  # found, not_found, ambiguous, error
    composite_key: dict[str, Any] | None = None
    entry_id: str | None = None
    candidates: list[LookupCandidate] = Field(
        default_factory=list,
        description="When status is ambiguous: the entries the key resolves to (up to 10)",
    )
    error: str | None = None
    error_code: str | None = Field(default=None, description=ITEM_ERROR_CODE_DESCRIPTION)
    details: dict[str, Any] | None = Field(default=None, description=ITEM_ERROR_DETAILS_DESCRIPTION)


class BulkResolveResponse(BaseModel):
    """Response model for bulk resolve."""

    results: list[ResolveResponse]
    total: int
    found: int
    not_found: int
    ambiguous: int = 0
    errors: int


# =============================================================================
# Search API Models
# =============================================================================

class SearchItem(StrictModel):
    """Request model for structured search."""

    field_criteria: dict[str, str | int | float | bool] = Field(
        ...,
        min_length=1,
        description=(
            "Field-value pairs a key must hold, all of them: an entry matches "
            "when its primary key, or one of its active synonyms, has every "
            "field at the given value. Values are strings, numbers or "
            "booleans: search compares a field to one value, and does not "
            "reach into a nested or list value a key may hold"
        ),
    )
    restrict_to_namespaces: list[str] | None = Field(
        default=None,
        min_length=1,
        description="Only search in these namespaces (omit to search all; an empty list is refused)"
    )
    restrict_to_entity_types: list[str] | None = Field(
        default=None,
        min_length=1,
        description="Only search in these entity types (omit to search all; an empty list is refused)"
    )
    include_inactive: bool = Field(default=False)


class SearchByTermItem(StrictModel):
    """Request model for free-text term search."""

    term: str = Field(..., description="Term to search for across all composite key values")
    restrict_to_namespaces: list[str] | None = Field(
        default=None,
        min_length=1,
        description="Only search in these namespaces (omit to search all; an empty list is refused)"
    )
    restrict_to_entity_types: list[str] | None = Field(
        default=None,
        min_length=1,
        description="Only search in these entity types (omit to search all; an empty list is refused)"
    )
    include_inactive: bool = Field(default=False)
    limit: int | None = Field(
        default=None,
        ge=1,
        description="Max hits to return (None = all); total_matches still reports the full count"
    )


class SearchResult(BaseModel):
    """A single search result."""

    registry_id: str
    namespace: str
    entity_type: str
    matched_in: str  # "primary" or "synonym"
    matched_namespace: str
    matched_entity_type: str
    matched_composite_key: dict[str, Any]
    all_synonyms: list[Synonym]


class SearchResponse(BaseModel):
    """Response model for a search query.

    status distinguishes a genuinely empty result set ("ok") from a
    per-item failure ("error") — without it, a Mongo outage or a bug in
    the search path is indistinguishable from "0 matches" to every
    caller. error carries the failure message when status == "error".
    """

    index: int
    status: str = "ok"  # ok, error
    results: list[SearchResult]
    total_matches: int
    error: str | None = None
    error_code: str | None = Field(default=None, description=ITEM_ERROR_CODE_DESCRIPTION)
    details: dict[str, Any] | None = Field(default=None, description=ITEM_ERROR_DETAILS_DESCRIPTION)


class SearchBulkResponse(BaseModel):
    """Response model for bulk search."""

    results: list[SearchResponse]


# =============================================================================
# Update API Models
# =============================================================================

class UpdateEntryItem(StrictModel):
    """Request model for updating an entry."""

    entry_id: str
    source_info: SourceInfo | None = None
    metadata: dict[str, Any] | None = None
    updated_by: str | None = Field(
        default=None,
        description=(
            "A free-text note on who made the change, kept as the entry's "
            "actor_note; the entry's updated_by is the authenticated caller"
        ),
    )


class UpdateEntryResponse(BaseModel):
    """Response model for an update operation."""

    index: int
    status: str  # updated, not_found, error
    registry_id: str | None = None
    error: str | None = None
    error_code: str | None = Field(default=None, description=ITEM_ERROR_CODE_DESCRIPTION)
    details: dict[str, Any] | None = Field(default=None, description=ITEM_ERROR_DETAILS_DESCRIPTION)


# =============================================================================
# Delete API Models
# =============================================================================

class DeleteItem(StrictModel):
    """Request model for deleting (deactivating) or hard-deleting an entry."""

    entry_id: str
    hard_delete: bool = Field(default=False, description="Permanently remove entry (requires namespace deletion_mode='full')")
    rollback_uncommitted: bool = Field(
        default=False,
        description=(
            "Roll back a just-allocated entry whose backing object was never "
            "committed (e.g. a document create that failed on synonym "
            "registration). Hard-deletes the entry and releases its claims "
            "while BYPASSING the namespace deletion_mode='full' gate. Honored "
            "ONLY for privileged callers (wip-admins / wip-services) — it is a "
            "trusted-service write-rollback primitive, not a way for ordinary "
            "keys to circumvent retain-mode. Implies hard_delete."
        ),
    )
    owner_hard_deleted: bool = Field(
        default=False,
        description=(
            "The owning service has already permanently deleted the backing "
            "object under a documented exemption from deletion_mode (terms of "
            "a mutable terminology), so the entry must go too — otherwise its "
            "synonyms keep resolving to an object that no longer exists. "
            "BYPASSES the deletion_mode='full' gate. Honored ONLY for "
            "privileged callers (wip-admins / wip-services). Implies hard_delete."
        ),
    )
    updated_by: str | None = Field(
        default=None,
        description=(
            "A free-text note on who made the change, kept as the entry's "
            "actor_note; the entry's updated_by is the authenticated caller"
        ),
    )


class DeleteResponse(BaseModel):
    """Response model for a delete operation."""

    index: int
    status: str  # deactivated, deleted, not_found, error
    registry_id: str | None = None
    error: str | None = None
    error_code: str | None = Field(default=None, description=ITEM_ERROR_CODE_DESCRIPTION)
    details: dict[str, Any] | None = Field(default=None, description=ITEM_ERROR_DETAILS_DESCRIPTION)


# =============================================================================
# Entry Lifecycle API Models (retire / revive an entity's synonyms)
# =============================================================================

class EntryLifecycleItem(StrictModel):
    """Request model for deactivating or reactivating an entry."""

    entry_id: str = Field(..., description="Canonical ID of the entry whose entity was retired or revived")
    updated_by: str | None = Field(
        default=None,
        description=(
            "A free-text note on who made the change, kept as the entry's "
            "actor_note; the entry's updated_by is the authenticated caller"
        ),
    )


class EntryLifecycleResponse(BaseModel):
    """Per-item result of a deactivate or reactivate."""

    index: int
    status: str  # deactivated, reactivated, unchanged, not_found, error
    registry_id: str | None = None
    released: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Composite keys of the synonyms released (deactivate)",
    )
    reclaimed: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Composite keys of the synonyms claimed again (reactivate)",
    )
    not_reclaimed: list[dict[str, Any]] = Field(
        default_factory=list,
        description=(
            "Synonyms another entry took while this one was retired: "
            "{composite_key, held_by}; each is also named in warnings."
        ),
    )
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None
    error_code: str | None = Field(default=None, description=ITEM_ERROR_CODE_DESCRIPTION)
    details: dict[str, Any] | None = Field(default=None, description=ITEM_ERROR_DETAILS_DESCRIPTION)


class BulkEntryLifecycleResponse(BaseModel):
    """Wrapped response for bulk deactivate / reactivate."""

    results: list[EntryLifecycleResponse]
    total: int
    succeeded: int
    failed: int
    dry_run: bool = False


class BulkUpdateResponse(BaseModel):
    """Wrapped response for bulk update operations."""

    results: list[UpdateEntryResponse]
    total: int
    succeeded: int
    failed: int


class BulkDeleteResponse(BaseModel):
    """Wrapped response for bulk delete operations."""

    results: list[DeleteResponse]
    total: int
    succeeded: int
    failed: int


class BulkSynonymAddResponse(BaseModel):
    """Wrapped response for bulk synonym add operations."""

    results: list[AddSynonymResponse]
    total: int
    succeeded: int
    failed: int


class BulkSynonymRemoveResponse(BaseModel):
    """Wrapped response for bulk synonym remove operations."""

    results: list[RemoveSynonymResponse]
    total: int
    succeeded: int
    failed: int


class BulkMergeResponse(BaseModel):
    """Wrapped response for bulk merge operations."""

    results: list[MergeResponse]
    total: int
    succeeded: int
    failed: int


# =============================================================================

# =============================================================================
# Unified Search API Models
# =============================================================================

class UnifiedSearchResultItem(BaseModel):
    """A single result from unified search."""

    entry_id: str
    namespace: str
    entity_type: str
    status: str
    primary_composite_key: dict[str, Any]
    synonyms: list[Synonym] = Field(default_factory=list)
    source_info: SourceInfo | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    created_by: str | None = Field(default=None, description="The authenticated caller who created the entry")
    updated_at: datetime
    updated_by: str | None = Field(
        default=None,
        description="The authenticated caller who last changed the entry; "
        "null until the entry is first changed after it was created",
    )
    actor_note: str | None = Field(
        default=None,
        description="Free text the caller sent on who acted, with the write that last set created_by or updated_by",
    )
    matched_via: str = Field(
        ...,
        description="How the match was found: entry_id, composite_key_value, synonym_key_value"
    )
    matched_value: str = Field(
        ...,
        description="The actual value that matched the query"
    )
    resolution_path: str = Field(
        ...,
        description="Human-readable resolution path (e.g., 'V1-001 → synonym → 019abc42-... (wip-terms)')"
    )


class UnifiedSearchResponse(BaseModel):
    """Response model for unified search."""

    items: list[UnifiedSearchResultItem]
    total: int
    page: int
    page_size: int
    query: str


# =============================================================================
# Entry Detail API Models
# =============================================================================

class EntryDetailResponse(BaseModel):
    """Full detail response for a single registry entry."""

    entry_id: str
    namespace: str
    entity_type: str
    primary_composite_key: dict[str, Any]
    primary_composite_key_hash: str
    synonyms: list[Synonym] = Field(default_factory=list)
    source_info: SourceInfo | None = None
    search_values: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    status: str
    created_at: datetime
    created_by: str | None = Field(default=None, description="The authenticated caller who created the entry")
    updated_at: datetime
    updated_by: str | None = Field(
        default=None,
        description="The authenticated caller who last changed the entry; "
        "null until the entry is first changed after it was created",
    )
    actor_note: str | None = Field(
        default=None,
        description="Free text the caller sent on who acted, with the write that last set created_by or updated_by",
    )
