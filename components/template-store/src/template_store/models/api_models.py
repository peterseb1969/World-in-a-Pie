"""API request/response models for the Template Store service."""

import re
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Canonical bulk-response models live in wip_auth.bulk_models (CASE-395).
# Re-exported here under the template-store-facing names so existing
# callers keep working without re-defining the schema.
from wip_auth.bulk_models import (
    TemplateBulkResponse as BulkResponse,  # noqa: F401
)
from wip_auth.bulk_models import (
    TemplateBulkResultItem as BulkResultItem,  # noqa: F401
)

from .field import FieldDefinition
from .rule import Condition, ValidationRule
from .template import EndpointRef, ReportingConfig, TemplateMetadata, TemplateUsage


class StrictModel(BaseModel):
    """Base for API request models — rejects unknown fields."""
    model_config = ConfigDict(extra='forbid')


def _reject_unknown_rule_keys(rules: Any) -> Any:
    """Refuse a rule or condition key the models do not know.

    ValidationRule and Condition also hydrate stored templates, so they stay
    lenient; the request side is checked here instead. Ignored, a misspelled
    key changes what the rule means without a word: a rule written with
    ``condition`` (singular) loses its condition and holds for every
    document.
    """
    if not isinstance(rules, list):
        return rules
    for i, rule in enumerate(rules):
        if not isinstance(rule, dict):
            continue
        unknown = set(rule) - set(ValidationRule.model_fields)
        if unknown:
            raise ValueError(f"rules[{i}]: unknown key(s) {sorted(unknown)}")
        for j, condition in enumerate(rule.get("conditions") or []):
            if isinstance(condition, dict):
                unknown = set(condition) - set(Condition.model_fields)
                if unknown:
                    raise ValueError(
                        f"rules[{i}].conditions[{j}]: unknown key(s) {sorted(unknown)}"
                    )
    return rules


class EndpointRefIn(StrictModel):
    """An edge-type endpoint as a caller may submit it.

    Only ``lookup_value`` is honored — ``resolved`` is server-owned and is
    recomputed from the lookup at ingress, so a GET → POST round-trip of a
    served template is valid input without letting a caller pin a stale or
    foreign canonical id. Plain strings are accepted wherever this model is
    (a bare value, ``ns:VALUE``, or an id), so existing callers are
    unaffected.
    """

    lookup_value: str = Field(
        description="The endpoint reference — template value, ns:VALUE, or canonical id"
    )
    resolved: str | None = Field(
        default=None,
        description="Ignored on write — the platform resolves lookup_value itself"
    )


# The submitted form of one endpoint: a bare string or a full entry.
EndpointRefInput = str | EndpointRefIn


def endpoint_lookups(items: list[Any] | None) -> list[str]:
    """Project endpoints to their lookup strings, order-preserving.

    Accepts every shape an endpoint travels as — a bare string, a submitted
    ``EndpointRefIn``, or a stored/served ``EndpointRef`` — since callers on
    the write, widen, and activation paths hold different ones.
    """
    return [
        item if isinstance(item, str) else item.lookup_value
        for item in (items or [])
    ]


# The reporting layer names each template version's physical table
# ``<base>__v<N>`` (per-version reporting split). A template value or
# cosmetic reporting.table_name ending in the reserved suffix would make
# one entity's base name collide with another entity's version table
# (``sample__v3`` vs ``sample`` v3), so the suffix is rejected at the API
# boundary — the only collision class the naming scheme has.
_RESERVED_TABLE_SUFFIX = re.compile(r"__v[0-9]+$")
# Characters that would split a NATS subject token or make it a wildcard.
_SUBJECT_UNSAFE = re.compile(r"[.*>\s]")
# The by-value routes address a template value as one URL path segment
# (/templates/by-value/<value>), and '%2F' is percent-decoded to '/' before
# routing, so '/' inside a value can never be sent back on that door.
_PATH_SPLITTING_CHAR = "/"


def _path_splitting_reason(value: str, what: str) -> str:
    return (
        f"{what} {value!r} contains {_PATH_SPLITTING_CHAR!r}: the value is one "
        "URL path segment on the by-value routes, and a percent-encoded %2F "
        "is decoded back to '/' before routing — such a value could never be "
        "read back by value"
    )


def _reject_reserved_suffix(value: str, what: str) -> str:
    if _RESERVED_TABLE_SUFFIX.search(value):
        raise ValueError(
            f"{what} must not end in the reserved reporting suffix "
            f"'__v<N>' (got {value!r}) — it would collide with a "
            "per-version reporting table name"
        )
    return value


# The reporting layer names a template's tables from a base: its
# reporting.table_name, or ``doc_<value lowercased>``. Version N's table is
# ``<base>__v<N>``, and PostgreSQL identifiers end at 63 bytes, so a base of
# more than 59 bytes leaves no room for even ``__v1``: such a template could
# never be synced. 59 bytes fit versions 1 to 9.
_REPORTING_BASE_MAX_BYTES = 59


def _reject_unsyncable_base(value: str, table_name: str | None) -> None:
    if table_name:
        base, what = table_name, f"reporting.table_name {table_name!r}"
    else:
        base, what = f"doc_{value.lower()}", f"Template value {value!r}"
    size = len(base.encode("utf-8"))
    if size > _REPORTING_BASE_MAX_BYTES:
        raise ValueError(
            f"{what} is too long for its reporting tables: their base name "
            f"{base!r} is {size} bytes, and a version's table "
            f"'<base>__v<N>' must fit PostgreSQL's 63-byte limit, so the base "
            f"may be at most {_REPORTING_BASE_MAX_BYTES} bytes (a template "
            "value of at most 55 bytes when reporting.table_name is not set). "
            "Shorten it, or set a shorter reporting.table_name"
        )


def reporting_version_table_overflow(
    value: str, table_name: str | None, version: int,
) -> str | None:
    """Why version ``version`` of a template could not be synced, or None.

    Its reporting table is ``<base>__v<version>``; past 63 bytes PostgreSQL
    cannot name it. A base the create check admits (at most 59 bytes) fits
    versions 1 to 9; version 10 needs a base of at most 58, and so on."""
    base = table_name or f"doc_{value.lower()}"
    name = f"{base}__v{version}"
    size = len(name.encode("utf-8"))
    if size <= 63:
        return None
    return (
        f"Version {version} of template {value!r} cannot be synced to "
        f"reporting: its table name {name!r} would be {size} bytes, over "
        "PostgreSQL's 63-byte limit. The value and reporting.table_name are "
        "fixed once the template exists: create a template under a shorter "
        "value to go on"
    )


# =============================================================================
# TEMPLATE API MODELS
# =============================================================================

class CreateTemplateRequest(StrictModel):
    """Request to create a new template."""

    value: str = Field(
        ...,
        description="Human-readable value (e.g., 'PERSON')"
    )
    label: str = Field(
        ...,
        description="Display label"
    )
    description: str | None = Field(
        default=None,
        description="Detailed description"
    )
    template_id: str | None = Field(
        default=None,
        description="Pre-assigned template ID (for restore/migration — Registry uses as-is instead of generating)"
    )
    version: int | None = Field(
        default=None,
        description="Pre-assigned version (for restore/migration, with template_id): skips the existing-value check and version computation; the identity is still registered with the Registry"
    )
    namespace: str = Field(
        ...,
        description="Namespace for the template"
    )
    extends: str | None = Field(
        default=None,
        description="Parent template ID for inheritance"
    )
    extends_version: int | None = Field(
        default=None,
        description="Pinned parent version. Required (non-null) whenever the template declares 'extends' — a null there is rejected; the parent is validated against this exact pinned version, never 'latest'. Null only when there is no parent."
    )
    identity_fields: list[str] = Field(
        default_factory=list,
        description="Fields that form the composite identity key"
    )
    header_fields: list[str] = Field(
        default_factory=list,
        description=(
            "Fields to include in peer/header projections. "
            "Bare names → data.<name>; metadata.custom.<name> paths allowed. "
            "Empty → projection falls back to identity_fields."
        )
    )
    renames: dict[str, str] | None = Field(
        default=None,
        description=(
            "Field renames relative to the previous version, {new_field: old_field}. "
            "Only meaningful when this create versions an existing template (create "
            "is an upsert); rejected on a first version. Identity fields cannot be "
            "renamed. Declared renames migrate losslessly and map in reporting."
        )
    )
    usage: TemplateUsage = Field(
        default=TemplateUsage.ENTITY,
        description="Usage class: entity (default), reference, or relationship. Immutable after creation."
    )
    source_templates: list[EndpointRefInput] = Field(
        default_factory=list,
        description=(
            "Templates allowed as edge source (required when usage=relationship; "
            "rejected with an error on non-relationship templates). Each entry is "
            "a template value, a canonical template_id, ns:VALUE, or a full "
            "{lookup_value, resolved} entry; stored and returned as two-half "
            "entries whose resolved half the platform fills"
        )
    )
    target_templates: list[EndpointRefInput] = Field(
        default_factory=list,
        description=(
            "Templates allowed as edge target (required when usage=relationship; "
            "rejected with an error on non-relationship templates). Each entry is "
            "a template value, a canonical template_id, ns:VALUE, or a full "
            "{lookup_value, resolved} entry; stored and returned as two-half "
            "entries whose resolved half the platform fills"
        )
    )
    versioned: bool = Field(
        default=True,
        description="True = updates create new versions; False = overwrite in place. Immutable after creation."
    )
    fields: list[FieldDefinition] = Field(
        default_factory=list,
        description="Field definitions"
    )
    rules: list[ValidationRule] = Field(
        default_factory=list,
        description="Cross-field validation rules"
    )
    metadata: TemplateMetadata | None = Field(
        default=None,
        description="Additional metadata"
    )
    reporting: ReportingConfig | None = Field(
        default=None,
        description="Configuration for PostgreSQL reporting sync"
    )
    created_by: str | None = Field(
        default=None,
        description="User or system creating this template"
    )
    status: str | None = Field(
        default=None,
        description="Initial status: 'active' (default) or 'draft' (skips reference validation)"
    )

    @field_validator("value")
    @classmethod
    def _value_reserved_suffix(cls, v: str) -> str:
        if _SUBJECT_UNSAFE.search(v):
            raise ValueError(
                f"Template value {v!r} contains '.', '*', '>' or whitespace: the "
                "value is a token of the template's event subject "
                "(wip.templates.<value>.<event>), which those would split or "
                "turn into a wildcard"
            )
        if _PATH_SPLITTING_CHAR in v:
            raise ValueError(_path_splitting_reason(v, "Template value"))
        return _reject_reserved_suffix(v, "Template value")

    @field_validator("rules", mode="before")
    @classmethod
    def _rules_known_keys(cls, v: Any) -> Any:
        return _reject_unknown_rule_keys(v)

    @model_validator(mode="after")
    def _table_name_reserved_suffix(self) -> "CreateTemplateRequest":
        table_name = self.reporting.table_name if self.reporting else None
        if table_name:
            _reject_reserved_suffix(table_name, "reporting.table_name")
        _reject_unsyncable_base(self.value, table_name)
        return self


class UpdateTemplateRequest(StrictModel):
    """Request to update an existing template."""

    value: str | None = Field(
        default=None,
        description=(
            "Must equal the current value when provided — the name is the "
            "template's identity and is immutable; a rename is a fork "
            "(create a new template), never a new version"
        )
    )
    label: str | None = Field(
        default=None,
        description="New display label"
    )
    description: str | None = Field(
        default=None,
        description="New description"
    )
    extends: str | None = Field(
        default=None,
        description="Parent template ID (changing creates new version)"
    )
    extends_version: int | None = Field(
        default=None,
        description="Pinned parent version. Required (non-null) whenever the template declares 'extends' — a null there is rejected; the parent is validated against this exact pinned version, never 'latest'. Null only when there is no parent."
    )
    identity_fields: list[str] | None = Field(
        default=None,
        description=(
            "Must equal the current identity_fields when provided — the "
            "identity declaration is immutable across versions (document "
            "identity must stay comparable across the whole version "
            "catalog); changing it is a fork (create a new template)"
        )
    )
    header_fields: list[str] | None = Field(
        default=None,
        description="Update peer-projection fields"
    )
    renames: dict[str, str] | None = Field(
        default=None,
        description=(
            "Field renames this new version declares relative to the current "
            "one, {new_field: old_field}. Identity fields cannot be renamed."
        )
    )
    fields: list[FieldDefinition] | None = Field(
        default=None,
        description="Update field definitions"
    )
    rules: list[ValidationRule] | None = Field(
        default=None,
        description="Update validation rules"
    )
    metadata: TemplateMetadata | None = Field(
        default=None,
        description="Update metadata"
    )
    reporting: ReportingConfig | None = Field(
        default=None,
        description="Update reporting configuration"
    )
    updated_by: str | None = Field(
        default=None,
        description="User or system updating this template"
    )

    @field_validator("rules", mode="before")
    @classmethod
    def _rules_known_keys(cls, v: Any) -> Any:
        return _reject_unknown_rule_keys(v)

    @model_validator(mode="after")
    def _update_reserved_suffix(self) -> "UpdateTemplateRequest":
        if self.reporting and self.reporting.table_name:
            _reject_reserved_suffix(
                self.reporting.table_name, "reporting.table_name"
            )
            _reject_unsyncable_base("", self.reporting.table_name)
        return self


class AddEndpointsRequest(StrictModel):
    """Request to additively widen an edge type's allowed endpoint set."""

    add_source_templates: list[EndpointRefInput] = Field(
        default_factory=list,
        description="Endpoints to ADD to source_templates (additive-only); value, id, ns:VALUE, or {lookup_value} entry",
    )
    add_target_templates: list[EndpointRefInput] = Field(
        default_factory=list,
        description="Endpoints to ADD to target_templates (additive-only); value, id, ns:VALUE, or {lookup_value} entry",
    )


class TemplateResponse(BaseModel):
    """Response containing template details."""

    template_id: str
    namespace: str
    value: str
    label: str
    description: str | None = None
    version: int = 1
    extends: str | None = None
    extends_version: int | None = None
    identity_fields: list[str] = []
    # Server-owned: the identity paths whose value is a term or reference,
    # nested paths included; null on drafts. See the Template model.
    referent_identity_paths: list[str] | None = None
    header_fields: list[str] = []
    renames: dict[str, str] | None = None
    usage: TemplateUsage = TemplateUsage.ENTITY
    # Two-half endpoint entries — the declaration as stored. The entries are
    # the one read shape: consumers render lookup_value for humans and use
    # resolved for exact-id needs.
    source_templates: list[EndpointRef] = []
    target_templates: list[EndpointRef] = []
    versioned: bool = True
    fields: list[FieldDefinition] = []
    rules: list[ValidationRule] = []
    metadata: TemplateMetadata
    reporting: ReportingConfig | None = None
    status: str
    created_at: datetime
    created_by: str | None = None
    updated_at: datetime
    updated_by: str | None = None


class TemplateListResponse(BaseModel):
    """Response for listing templates."""

    items: list[TemplateResponse]
    total: int
    page: int = 1
    page_size: int = 50
    pages: int = 0


class TemplateUpdateResponse(BaseModel):
    """Response after updating a template."""

    template_id: str
    value: str
    version: int
    is_new_version: bool = Field(
        ...,
        description="True if a new version was created"
    )
    changed: bool = Field(
        ...,
        description="True if the template changed: a new version, or a reporting change made in place"
    )
    previous_version: int | None = Field(
        default=None,
        description="Previous version number if a new version was created"
    )
    warnings: list[str] = Field(
        default_factory=list,
        description=(
            "What the update did not complete: the Registry's warnings when the version "
            "revived the template, and the reporting sync_strategy when it could not be "
            "propagated to the template's other versions"
        ),
    )


class TemplateReactivateResponse(TemplateResponse):
    """A reactivated template version, with what the revival did not do."""

    warnings: list[str] = Field(
        default_factory=list,
        description=(
            "The Registry's warnings when the reactivation revived the template: a "
            "synonym another entity took meanwhile stays with it"
        ),
    )


# =============================================================================
# BULK OPERATION MODELS
# =============================================================================
# Canonical models live in wip_auth.bulk_models (CASE-395) — imported at
# the top of this file and re-exported as BulkResponse / BulkResultItem.


class UpdateTemplateItem(UpdateTemplateRequest):
    """Item in a bulk template update request — includes the ID."""

    template_id: str = Field(..., description="ID of template to update")


class DeleteItem(StrictModel):
    """Item in a bulk delete request."""

    id: str = Field(..., description="ID of entity to delete")
    version: int | None = Field(default=None, description="Specific version to delete. Required for soft-delete — a version-less deactivate is rejected (it would ambiguously target the latest version during a version event). Hard-delete without a version removes ALL versions.")
    force: bool = Field(default=False, description="Soft-delete only: deactivate even if active documents use the template. Has no effect on hard-delete.")
    hard_delete: bool = Field(default=False, description="Permanently remove (requires namespace deletion_mode='full'). Refused while any document row of any status references the template, or when that cannot be verified — delete those documents first.")
    updated_by: str | None = Field(default=None, description="User performing deletion")


# =============================================================================
# VALIDATION MODELS
# =============================================================================

class ValidationError(BaseModel):
    """A validation error."""

    field: str
    code: str
    message: str


class ValidationWarning(BaseModel):
    """A validation warning."""

    field: str
    code: str
    message: str


class ValidateTemplateRequest(StrictModel):
    """Request to validate a template's references."""

    check_terminologies: bool = Field(
        default=True,
        description="Validate terminology references exist in Def-Store"
    )
    check_templates: bool = Field(
        default=True,
        description="Validate template references (extends, nested) exist"
    )


class ValidateTemplateResponse(BaseModel):
    """Response for template validation."""

    valid: bool
    template_id: str
    errors: list[ValidationError] = []
    warnings: list[ValidationWarning] = []
    will_also_activate: list[str] | None = Field(
        default=None,
        description="Template IDs of other draft templates that would be activated together (draft templates only)"
    )


class ActivationDetail(BaseModel):
    """Detail for a single template in an activation operation."""

    template_id: str
    value: str
    status: str = Field(
        ...,
        description="Result: 'activated' or 'would_activate' (dry_run)"
    )


class ActivateTemplateResponse(BaseModel):
    """Response for template activation."""

    activated: list[str] = Field(
        default_factory=list,
        description="Template IDs that were activated"
    )
    activation_details: list[ActivationDetail] = Field(
        default_factory=list,
        description="Details for each template in the activation set"
    )
    total_activated: int = 0
    errors: list[ValidationError] = Field(
        default_factory=list,
        description="Validation errors preventing activation"
    )
    warnings: list[ValidationWarning] = Field(
        default_factory=list,
        description="Validation warnings"
    )


class CascadeResult(BaseModel):
    """Result of cascading a parent update to a single child template."""

    value: str
    old_template_id: str
    new_template_id: str | None = None
    new_version: int | None = None
    status: str = Field(
        ...,
        description="updated, unchanged, or error"
    )
    error: str | None = None
    error_code: str | None = Field(
        default=None,
        description="Machine-readable error code, set when status is 'error'.",
    )
    details: dict[str, Any] | None = None


class CascadeResponse(BaseModel):
    """Response for template cascade operation."""

    parent_template_id: str
    parent_value: str
    parent_version: int
    total: int
    updated: int
    unchanged: int
    failed: int
    results: list[CascadeResult]


class ValidateDocumentRequest(StrictModel):
    """Request to validate a document against a template."""

    data: dict[str, Any] = Field(
        ...,
        description="Document data to validate"
    )


class ValidateDocumentResponse(BaseModel):
    """Response for document validation."""

    valid: bool
    template_id: str
    identity_hash: str | None = None
    errors: list[ValidationError] = []
    warnings: list[ValidationWarning] = []
