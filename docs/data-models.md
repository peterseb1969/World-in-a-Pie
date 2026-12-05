# Data Models

This document defines the conceptual data structures used throughout World In a Pie (WIP).

---

## Overview

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                           DATA MODEL HIERARCHY                             │
├─────────────────────────────────────────────────────────────────────────────┤
│                                                                            │
│   DEF-STORE                    TEMPLATE STORE              DOCUMENT STORE  │
│   ══════════                   ══════════════              ══════════════   │
│                                                                            │
│   ┌──────────────┐            ┌──────────────┐            ┌──────────────┐ │
│   │ Terminology  │            │   Template   │            │   Document   │ │
│   │              │◄───────────│              │◄───────────│              │ │
│   │ • term_id    │  canonical │ • template_id│  conforms  │ • document_id│ │
│   │ • value      │  IDs       │ • value      │  to        │ • template_id│ │
│   │ • label      │            │ • version    │            │ • version    │ │
│   │              │            │ • fields[]   │            │ • data{}     │ │
│   └──────────────┘            │ • rules[]    │            │ • term_refs[]│ │
│          │                    │ • reporting{}│            │ • refs[]     │ │
│          │ contains           └──────────────┘            └──────────────┘ │
│          ▼                           │                                     │
│   ┌──────────────┐                   │ contains                            │
│   │    Term      │                   ▼                                     │
│   │              │            ┌──────────────────┐                         │
│   │ • term_id    │            │  FieldDefinition │                         │
│   │ • value      │◄───────────│ • name, label    │                         │
│   │ • names[]    │  canonical │ • type           │                         │
│   │ • label?     │  IDs       │ • terminology_ref│                         │
│   │ • parent_id  │            │ • template_ref   │                         │
│   └──────────────┘            │ • version_strategy│                        │
│                               └──────────────────┘                         │
│                                                                            │
│   Note: Terms have NO versioning - changes tracked via audit log           │
│   Note: Templates can have multiple active versions simultaneously         │
│   Note: Documents store both original data AND resolved term_references    │
│   Note: All IDs are UUID7 by default; custom namespaces can configure      │
│         prefixed or other ID algorithms per entity type                    │
│                                                                            │
└─────────────────────────────────────────────────────────────────────────────┘
```

---

## Def-Store Models

### Terminology

A terminology is a controlled vocabulary containing related terms. **Terminologies do not have versioning.**

```python
class Terminology(BaseModel):
    """A controlled vocabulary containing related terms."""

    namespace: str = Field(
        ...,
        description="Namespace for data isolation"
    )
    terminology_id: str = Field(
        ...,
        description="Unique identifier from Registry (UUID7 by default)"
    )
    value: str = Field(
        ...,
        description="Short identifier for the terminology (unique within namespace)",
        examples=["DOC_STATUS", "COUNTRY", "DEPARTMENT"]
    )
    label: str = Field(
        ...,
        description="Human-readable display label",
        examples=["Document Status", "Country", "Department"]
    )
    description: str | None = Field(
        None,
        description="Detailed description of the terminology"
    )
    case_sensitive: bool = Field(
        default=False,
        description="Whether term matching is case-sensitive"
    )
    allow_multiple: bool = Field(
        default=False,
        description="Whether multiple terms can be selected"
    )
    mutable: bool = Field(
        default=False,
        description="When True, terms can be hard-deleted (not just deprecated). Cannot change while the terminology holds a term of any status."
    )
    status: Literal["active", "inactive"] = Field(
        default="active",
        description="Lifecycle status"
    )
    term_count: int = Field(
        default=0,
        description="Denormalized count of active terms"
    )
    metadata: TerminologyMetadata = Field(
        default_factory=TerminologyMetadata,
        description="Additional metadata (source, version, language, custom)"
    )
    created_at: datetime
    created_by: str = Field(
        ...,
        description="Identity string (e.g., 'apikey:legacy', 'user:admin-001')"
    )
    updated_at: datetime | None = None
    updated_by: str | None = None
```

**Example:**
```json
{
  "namespace": "wip",
  "terminology_id": "019469a0-1234-7abc-8def-abcdef123456",
  "value": "DOC_STATUS",
  "label": "Document Status",
  "description": "Controlled vocabulary for document lifecycle states",
  "case_sensitive": false,
  "allow_multiple": false,
  "status": "active",
  "term_count": 4,
  "metadata": {
    "source": "system",
    "language": "en"
  },
  "created_at": "2024-01-15T10:00:00Z",
  "created_by": "apikey:legacy",
  "updated_at": "2024-02-01T14:30:00Z",
  "updated_by": "user:admin-001"
}
```

### Term

A single concept within a terminology. **Terms do not have versioning — all changes are tracked in an audit log.**

```python
class Term(BaseModel):
    """An individual concept within a terminology."""

    namespace: str = Field(
        ...,
        description="Namespace for data isolation"
    )
    term_id: str = Field(
        ...,
        description="Unique identifier from Registry (UUID7 by default)"
    )
    terminology_id: str = Field(
        ...,
        description="Parent terminology reference"
    )
    terminology_value: str | None = Field(
        None,
        description="Denormalized parent terminology value for efficient lookups"
    )
    value: str = Field(
        ...,
        description="Primary value (unique within terminology)",
        examples=["Draft", "Under Review", "Approved", "Archived"]
    )
    names: list[TermName] = Field(
        default_factory=list,
        description="Alternative names that resolve to this term. Each name "
                    "carries: value (required), type (optional, from the "
                    "extensible _NAME_TYPES terminology: INN, TRADE_GLOBAL, "
                    "TRADE_LOCAL, CODE, REGISTRY_ID, SYNONYM, ABBREVIATION), "
                    "language (optional, ISO 639-1), source (optional), and "
                    "preferred (at most one per (type, language) group)."
    )
    label: str | None = Field(
        None,
        description="Display label (defaults to value if not set)"
    )
    description: str | None = Field(
        None,
        description="Detailed description"
    )
    status: Literal["active", "deprecated", "inactive"] = Field(
        default="active"
    )
    parent_term_id: str | None = Field(
        None,
        description="Parent term ID for hierarchical taxonomies"
    )
    sort_order: int = Field(
        default=0,
        description="Display order within terminology"
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Additional metadata (mappings, etc.)"
    )
    deprecated_reason: str | None = None
    replaced_by_term_id: str | None = None
    created_at: datetime
    created_by: str
    updated_at: datetime | None = None
    updated_by: str | None = None
```

**Example:**
```json
{
  "namespace": "wip",
  "term_id": "019469a0-5678-7abc-8def-abcdef567890",
  "terminology_id": "019469a0-1234-7abc-8def-abcdef123456",
  "terminology_value": "DOC_STATUS",
  "value": "Draft",
  "names": [
    { "value": "DRAFT" },
    { "value": "draft" },
    { "value": "New", "type": "SYNONYM" },
    { "value": "Entwurf", "language": "de" },
    { "value": "Brouillon", "language": "fr" }
  ],
  "label": "Draft",
  "description": "Document is in draft state, not yet submitted for review",
  "status": "active",
  "parent_term_id": null,
  "sort_order": 1,
  "metadata": {
    "workflow_step": 1
  },
  "created_at": "2024-01-15T10:00:00Z",
  "created_by": "apikey:legacy"
}
```

API compatibility: the term API still accepts plain-string `aliases`
(stored as untyped names) and legacy `translations` (stored as
language-bearing names), and term responses serve derived `aliases` and
`translations` projections alongside the structured `names`.

### Term Name Resolution

When validating a value against a terminology, the system checks with
value precedence — every term's canonical value before any term's names,
so a name can never shadow another term's value:
1. **value** — Exact match on primary value (all terms)
2. **names** — Match against any name (all terms)

The validation response indicates which match type was used
(`matched_via: "alias"` for any name match, with the matched name and its
type in `matched_name`):

```json
{
  "terminology_value": "DOC_STATUS",
  "input_value": "DRAFT",
  "valid": true,
  "term_id": "019469a0-5678-7abc-8def-abcdef567890",
  "matched_via": "alias",
  "normalized_value": "Draft"
}
```

### Term Audit Log

Instead of versioning, term changes are recorded in an audit log:

```python
class TermAuditEntry(BaseModel):
    """An audit log entry for term changes."""

    namespace: str
    term_id: str          # == terminology_id on a terminology-level entry
    terminology_id: str
    action: Literal["created", "updated", "deprecated", "deleted", "restored", "merged"]
    changed_at: datetime
    changed_by: str
    changed_fields: list[str] = Field(
        default_factory=list,
        description="Fields that were modified"
    )
    previous_values: dict[str, Any] = Field(
        default_factory=dict
    )
    new_values: dict[str, Any] = Field(
        default_factory=dict
    )
```

Every lifecycle change is recorded: `created` / `updated` (term or
terminology written), `deprecated` (status, reason and replacement before and
after), `deleted` (a soft delete — `new_values.status: "inactive"` — or a
removal — `new_values.hard_delete: true`), `restored` (a terminology restore,
with `terms_reactivated`; or a failed merge's deprecation undone) and `merged`
(on the absorbed term: `merged_into`, `names_carried`). Terminology-level
entries carry `term_id == terminology_id`. The id-scoped audit reads return
only the entity's own namespace's rows and require read on it, also after a
hard delete.

**Example:**
```json
{
  "term_id": "019469a0-5678-7abc-8def-abcdef567890",
  "terminology_id": "019469a0-1234-7abc-8def-abcdef123456",
  "action": "updated",
  "changed_at": "2024-01-30T10:00:00Z",
  "changed_by": "user:admin-001",
  "changed_fields": ["names"],
  "previous_values": {"names": [{"value": "DRAFT"}]},
  "new_values": {"names": [{"value": "DRAFT"}, {"value": "draft"}, {"value": "New", "type": "SYNONYM"}]}
}
```

### Hierarchical Terms Example

```json
[
  {
    "term_id": "019469a0-aaaa-7abc-8def-000000000001",
    "terminology_id": "019469a0-aaaa-7abc-8def-000000000000",
    "value": "Engineering",
    "parent_term_id": null,
    "sort_order": 1
  },
  {
    "term_id": "019469a0-aaaa-7abc-8def-000000000002",
    "terminology_id": "019469a0-aaaa-7abc-8def-000000000000",
    "value": "Frontend",
    "parent_term_id": "019469a0-aaaa-7abc-8def-000000000001",
    "sort_order": 1
  },
  {
    "term_id": "019469a0-aaaa-7abc-8def-000000000003",
    "terminology_id": "019469a0-aaaa-7abc-8def-000000000000",
    "value": "Backend",
    "parent_term_id": "019469a0-aaaa-7abc-8def-000000000001",
    "sort_order": 2
  }
]
```

---

## Template Store Models

### Template

A schema definition for documents. **Multiple template versions can be active simultaneously** — for gradual migration, or when genuinely different versions serve different use cases (e.g., ongoing projects use v1 while new projects adopt v2).

```python
class Template(BaseModel):
    """A schema definition that documents must conform to."""

    namespace: str = Field(
        ...,
        description="Namespace for data isolation"
    )
    template_id: str = Field(
        ...,
        description="Unique identifier from Registry (UUID7 by default)"
    )
    value: str = Field(
        ...,
        description="Template value (shared across versions, unique within namespace)",
        examples=["PERSON", "EMPLOYEE", "PLANNED_VISIT"]
    )
    label: str = Field(
        ...,
        description="Human-readable display label",
        examples=["Person", "Employee Record", "Planned Visit"]
    )
    description: str | None = None
    version: int = Field(
        default=1,
        description="Version number (incremented on updates)"
    )
    status: Literal["draft", "active", "inactive"] = Field(
        default="active"
    )
    usage: Literal["entity", "reference", "relationship"] = Field(
        default="entity",
        description="Usage class — controls validation, query APIs, reporting shape. Immutable after creation."
    )
    source_templates: list[str] = Field(
        default_factory=list,
        description="Template values allowed as edge source (usage='relationship' only). Immutable after creation."
    )
    target_templates: list[str] = Field(
        default_factory=list,
        description="Template values allowed as edge target (usage='relationship' only). Immutable after creation."
    )
    versioned: bool = Field(
        default=True,
        description="True = updates create new versions; False = overwrite in place. Immutable after creation."
    )
    extends: str | None = Field(
        None,
        description="Parent template_id for inheritance"
    )
    extends_version: int | None = Field(
        None,
        description="Pinned parent version (None = always use latest parent version)"
    )
    identity_fields: list[str] = Field(
        default_factory=list,
        description="Fields that form the composite identity key"
    )
    fields: list[FieldDefinition] = Field(
        default_factory=list
    )
    rules: list[ValidationRule] = Field(
        default_factory=list
    )
    metadata: TemplateMetadata = Field(
        default_factory=TemplateMetadata,
        description="Domain, category, tags, custom metadata"
    )
    reporting: ReportingConfig | None = Field(
        None,
        description="PostgreSQL sync configuration"
    )
    created_at: datetime
    created_by: str
    updated_at: datetime | None = None
    updated_by: str | None = None
```

### FieldDefinition

A field definition within a template. Entity reference fields store **canonical IDs** (resolved from user-supplied values at template creation time).

```python
class FieldType(str, Enum):
    STRING = "string"
    NUMBER = "number"
    INTEGER = "integer"
    BOOLEAN = "boolean"
    DATE = "date"
    DATETIME = "datetime"
    TERM = "term"          # Term from a Def-Store terminology
    REFERENCE = "reference"  # Cross-entity reference (document, term, terminology, template)
    FILE = "file"            # Binary file attachment (object store)
    OBJECT = "object"        # Nested template
    ARRAY = "array"          # Collection of items


class ReferenceType(str, Enum):
    DOCUMENT = "document"      # Reference to another document
    TERM = "term"              # Reference to a term in a terminology
    TERMINOLOGY = "terminology"  # Reference to a terminology itself
    TEMPLATE = "template"      # Reference to a template itself


class VersionStrategy(str, Enum):
    LATEST = "latest"   # Accept any version of the same template family (default)
    PINNED = "pinned"   # Accept only the exact stored template version


class SemanticType(str, Enum):
    EMAIL = "email"          # RFC 5322 email address
    URL = "url"              # Valid HTTP(S) URL
    LATITUDE = "latitude"    # Geographic latitude (-90 to 90)
    LONGITUDE = "longitude"  # Geographic longitude (-180 to 180)
    PERCENTAGE = "percentage"  # Percentage value (0 to 100)
    DURATION = "duration"    # Time duration {value, unit}
    GEO_POINT = "geo_point"  # Geographic point {latitude, longitude}


class FieldDefinition(BaseModel):
    """A field definition within a template."""

    name: str
    label: str                          # Human-readable label
    type: FieldType
    mandatory: bool = False
    default_value: Any | None = None  # informational (client prefill); never applied to a document

    # For type=term: terminology reference (resolved from value at creation)
    terminology_ref: str | None = Field(
        None,
        description="Canonical terminology_id, resolved from terminology value at creation"
    )

    # For type=object: nested template (resolved from value at creation)
    template_ref: str | None = Field(
        None,
        description="Canonical template_id, resolved from template value at creation"
    )

    # For type=reference: unified reference configuration
    reference_type: ReferenceType | None = None
    target_templates: list[str] | None = Field(
        None,
        description="Canonical template_ids for document references (resolved from values at creation)"
    )
    include_subtypes: bool | None = Field(
        None,
        description="When true, also accepts documents from child templates via inheritance"
    )
    target_terminologies: list[str] | None = Field(
        None,
        description="Canonical terminology_ids for term references (resolved from values at creation)"
    )
    version_strategy: VersionStrategy | None = Field(
        None,
        description="How to resolve reference versions: latest (default) or pinned"
    )
    # Unset (null) means latest on the field declaration. A document's
    # references[].version_strategy records the strategy that was applied, so it
    # reads "latest" there — including when the field declared none. Only a
    # document reference resolves by it; on a term, terminology or template
    # reference the value is recorded but not applied.

    # For type=file
    file_config: FileFieldConfig | None = None

    # For type=array: item configuration. Unset, the items are not validated
    # one by one, and the table view types the column "unknown".
    array_item_type: FieldType | None = None
    array_terminology_ref: str | None = Field(
        None,
        description="Canonical terminology_id for array term items"
    )
    array_template_ref: str | None = Field(
        None,
        description="Canonical template_id for array object items"
    )
    array_file_config: FileFieldConfig | None = None

    # Validation constraints (nested object)
    validation: FieldValidation | None = None

    # Semantic type for universal data patterns
    semantic_type: SemanticType | None = None

    # Inheritance tracking (populated during resolution, not stored)
    inherited: bool | None = None
    inherited_from: str | None = None

    # Additional metadata
    metadata: dict[str, Any] = {}


class FieldValidation(BaseModel):
    pattern: str | None = None      # Regex pattern for string fields
    min_length: int | None = None
    max_length: int | None = None
    minimum: float | None = None    # Minimum numeric value
    maximum: float | None = None    # Maximum numeric value
    enum: list[Any] | None = None   # Allowed values (not term-based); an empty
                                   # list admits nothing — omit the key for no constraint


class FileFieldConfig(BaseModel):
    allowed_types: list[str] = ["*/*"]  # MIME type patterns
    max_size_mb: float = 10.0           # Max file size (up to 100MB)
    multiple: bool = False              # Allow multiple files
    max_files: int | None = None        # Max files when multiple=true
```

### ReportingConfig

Configuration for PostgreSQL sync:

```python
class ReportingConfig(BaseModel):
    """Configuration for reporting sync to PostgreSQL."""

    # One value each per template: a write that sets them on one version
    # sets them on every version. Turning sync off (sync_enabled false, or
    # sync_strategy "disabled") deletes the rows the template synced, in
    # every namespace's tables; turning it on again re-syncs its documents.
    sync_enabled: bool = Field(default=True)
    sync_strategy: Literal["latest_only", "all_versions", "disabled"] = Field(
        default="latest_only"
    )
    table_name: str | None = Field(
        None,
        description="Custom table name (default: doc_{value})"
    )
    include_metadata: bool = Field(default=True)
    # Accepted but not implemented: arrays stay one JSONB column, one row
    # per document.
    flatten_arrays: bool = Field(default=True)
    max_array_elements: int = Field(default=10)
```

### ValidationRule

Cross-field validation rules. Every rule may carry `conditions` (all must
hold, AND); with none, the rule applies to every document.

```python
class RuleType(str, Enum):
    CONDITIONAL_REQUIRED = "conditional_required"  # target_field required when the conditions hold
    CONDITIONAL_VALUE = "conditional_value"        # target_field in allowed_values when the conditions hold
    MUTUAL_EXCLUSION = "mutual_exclusion"          # at most one of target_fields has a value
    DEPENDENCY = "dependency"                       # target_field set → its conditions must hold
    PATTERN = "pattern"                             # target_field matches pattern (whole value)
    RANGE = "range"                                 # target_field is a number in minimum..maximum


class ValidationRule(BaseModel):
    type: RuleType
    description: str | None = None
    conditions: list[Condition] = []
    target_field: str | None = None          # all types but mutual_exclusion
    target_fields: list[str] | None = None   # mutual_exclusion: two or more
    required: bool | None = None             # conditional_required; only false turns it off
    allowed_values: list[Any] | None = None  # conditional_value
    pattern: str | None = None               # pattern
    minimum: float | None = None             # range (inclusive; either bound optional)
    maximum: float | None = None
    error_message: str | None = None


class Condition(BaseModel):
    field: str
    operator: Literal["equals", "not_equals", "in", "not_in", "exists", "not_exists"]
    value: Any = None  # a list for in / not_in; unused by exists / not_exists
```

A pattern or range rule checks a target that is present; an absent or null
target passes (make the field mandatory, or add a `conditional_required`
rule, to require it).

Template-store refuses, per item (`validation_failed`, `details.rule:
"invalid_rule"`), a rule document-store could not evaluate: a missing
`target_field`, `allowed_values` or (for `dependency`) `conditions`; fewer
than two `target_fields`; a pattern that does not compile; a range with no
finite bound or with minimum above maximum; an `in` / `not_in` condition
whose value is not a list. An unknown key in a rule or a condition is a 422.
A template stored before these checks can still hold such a rule; its
document writes fail with `invalid_rule` until the template is fixed.

**Template Example (as stored — all references are canonical IDs):**
```json
{
  "namespace": "wip",
  "template_id": "019469a0-cccc-7abc-8def-000000000001",
  "value": "PERSON",
  "label": "Person",
  "description": "Template for person records",
  "version": 3,
  "status": "active",
  "extends": null,
  "extends_version": null,
  "identity_fields": ["email"],
  "fields": [
    {
      "name": "first_name",
      "label": "First Name",
      "type": "string",
      "mandatory": true,
      "validation": { "min_length": 1, "max_length": 100 }
    },
    {
      "name": "last_name",
      "label": "Last Name",
      "type": "string",
      "mandatory": true
    },
    {
      "name": "email",
      "label": "Email",
      "type": "string",
      "mandatory": true,
      "semantic_type": "email"
    },
    {
      "name": "status",
      "label": "Status",
      "type": "term",
      "terminology_ref": "019469a0-1234-7abc-8def-abcdef123456"
    },
    {
      "name": "country",
      "label": "Country",
      "type": "term",
      "terminology_ref": "019469a0-1234-7abc-8def-abcdef999999"
    },
    {
      "name": "tax_id",
      "label": "Tax ID",
      "type": "string"
    },
    {
      "name": "addresses",
      "label": "Addresses",
      "type": "array",
      "array_item_type": "object",
      "array_template_ref": "019469a0-cccc-7abc-8def-000000000008"
    },
    {
      "name": "supervisor",
      "label": "Supervisor",
      "type": "reference",
      "reference_type": "document",
      "target_templates": ["019469a0-cccc-7abc-8def-000000000001"],
      "version_strategy": "latest",
      "include_subtypes": true
    }
  ],
  "rules": [
    {
      "type": "conditional_required",
      "description": "Tax ID required for German residents",
      "conditions": [
        {"field": "country", "operator": "equals", "value": "Germany"}
      ],
      "target_field": "tax_id",
      "error_message": "Tax ID is required for German residents"
    }
  ],
  "metadata": {
    "domain": "hr",
    "category": "master_data",
    "tags": ["person", "core"]
  },
  "reporting": {
    "sync_enabled": true,
    "sync_strategy": "latest_only",
    "table_name": "doc_person"
  },
  "created_at": "2024-01-15T10:00:00Z",
  "created_by": "apikey:legacy"
}
```

### Template Usage Annotation

`usage` is a top-level enum on every template that selects one of three lifecycles:

| `usage` | Meaning | Status |
|---|---|---|
| `entity` (default) | Full document lifecycle — what every v1.x template does today. | Shipping |
| `reference` | Reserved for lightweight LOV documents. Currently behaves like `entity`. | Placeholder |
| `relationship` | Typed, property-carrying edge between two documents. Enables write-time validation, query APIs, and reporting columns. | Shipping |

**The annotation changes behaviour, not structure.** An edge type is still a normal template stored in template-store; its documents are still normal MongoDB documents. What changes is what document-store enforces on write, what extra endpoints are reachable, and what columns reporting-sync provisions. Throughout this section "edge type" refers to the schema; "template" refers to the underlying storage representation.

#### Edge types (`usage: "relationship"`)

An edge type MUST declare:

- `source_templates: list[str]` — non-empty list of template values allowed as the source endpoint
- `target_templates: list[str]` — non-empty list of template values allowed as the target endpoint
- A reference field named **exactly** `source_ref` (`reference_type: "document"`, `target_templates` matching the template-level list)
- A reference field named **exactly** `target_ref` (same shape, against the target list)

The field-name convention (`source_ref` / `target_ref`) is mandatory — query APIs, lazy Mongo indexes (`(template_id, data.source_ref)` and `…target_ref`), and reporting-sync (`source_ref_id` / `target_ref_id` columns) all key on those names. Template-store enforces the shape on every create.

Documents under an edge type additionally enforce:

- `source_ref` and `target_ref` resolve to documents in templates listed in `source_templates` / `target_templates`
- `source_ref` lives in the edge document's own namespace — an edge is written where its source lives — and a source in another namespace is refused with `cross_namespace_relationship`. `target_ref` may point into another namespace: that side follows the ordinary reference gates (the edge namespace's `isolation_mode` / `allowed_external_refs` outbound, the target namespace's `inbound_references` plus the writer's read)
- An endpoint may be soft-deleted: the edge is accepted with a warning, as a plain reference to an inactive document is

See `docs/api-conventions.md` for the API surface (the `/relationships` and `/traverse` endpoints) and `docs/design/document-relationships.md` for the design rationale.

#### `versioned: false` lifecycle

`versioned: true` (default) — updates create new versions, full audit trail preserved.

`versioned: false` — updates overwrite the existing document in place; documents stay at `version: 1` forever. The document_id is stable across writes; the previous payload is gone. Useful for edge types where the relationship identity matters but its history doesn't.

#### Immutability

`usage`, `source_templates`, `target_templates`, and `versioned` are set at template creation and cannot be changed after — flipping them mid-life would silently reshape every existing document's lifecycle (e.g., `versioned: true → false` would orphan version history; `usage: "entity" → "relationship"` would skip validation that was supposed to gate the writes). To change them, create a new template (with a new value); migrate documents explicitly if needed.

### Template Versioning

When a template is updated, a **new version is created with the same `template_id`**. The `(template_id, version)` pair is the unique key. Multiple versions can be active simultaneously — for gradual migration, or when genuinely different versions serve different use cases (e.g., ongoing projects use v1 while new projects adopt v2).

| Operation | Result |
|-----------|--------|
| Create template (value=PERSON) | `019469a0-cccc-...`, version=1 |
| Update template | Same `019469a0-cccc-...`, version=2, **version 1 still active** |
| Update template | Same `019469a0-cccc-...`, version=3, **all versions still active** |

All versions share the same `template_id` and `value`. The `extends_version` field allows pinning inheritance to a specific parent version (None = always resolve latest active parent version).

---

## Document Store Models

### Document

The core data entity. Documents store original data plus resolved term references, entity references, and file references.

```python
class Document(BaseModel):
    """A validated document conforming to a template."""

    namespace: str = Field(
        ...,
        description="Namespace for data isolation"
    )
    document_id: str = Field(
        ...,
        description="Unique document ID from Registry (UUID7)"
    )
    template_id: str = Field(
        ...,
        description="Template ID this document conforms to"
    )
    template_version: int = Field(
        ...,
        description="Version of template used for validation"
    )
    template_value: str | None = Field(
        None,
        description="Template value (e.g., PERSON) for easier identification"
    )
    identity_hash: str = Field(
        ...,
        description="SHA-256 hash of identity field values"
    )
    version: int = Field(
        default=1,
        description="Document version number"
    )
    status: Literal["active", "inactive"] = Field(
        default="active"
    )
    data: dict[str, Any] = Field(
        ...,
        description="Original submitted document content"
    )

    # Resolved references (populated during validation)
    term_references: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Resolved term IDs: [{field_path, term_id, terminology_ref, matched_via}]"
    )
    references: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Resolved entity references: [{field_path, reference_type, resolved: {...}}]"
    )
    file_references: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Resolved file refs: [{field_path, file_id, filename, content_type, size_bytes, description}]"
    )

    metadata: DocumentMetadata = Field(
        default_factory=DocumentMetadata,
        description="Source system, warnings, custom metadata"
    )
    created_at: datetime
    created_by: str
    updated_at: datetime | None = None
    updated_by: str | None = None
    actor_note: str | None = None
```

`actor_note` is the caller's own text on who acted, sent with the write that made
this version (`created_by`) or the delete that retired it (`updated_by`), and is
none when that write sent none. It is never the actor: `created_by` and
`updated_by` hold the authenticated caller.

**Key design decisions:**

1. **`data`** stores the original submitted values (e.g., `"country": "Germany"`)
2. **`term_references`** stores resolved term IDs as an array of `{field_path, term_id, terminology_ref, matched_via}`
3. **`references`** stores resolved entity references (documents, terms, terminologies, templates)
4. **`file_references`** stores resolved file metadata for file fields
5. Both original data and resolved references are preserved for audit compliance

**Example:**
```json
{
  "namespace": "wip",
  "document_id": "0192abc1-def2-7abc-8def-123456789abc",
  "template_id": "019469a0-cccc-7abc-8def-000000000001",
  "template_value": "PERSON",
  "template_version": 3,
  "identity_hash": "a1b2c3d4e5f6g7h8i9j0...",
  "version": 2,
  "status": "active",
  "data": {
    "first_name": "Alice",
    "last_name": "Schmidt",
    "email": "alice@example.com",
    "status": "Approved",
    "country": "Germany",
    "tax_id": "12345678901",
    "addresses": [
      {
        "street": "Hauptstraße 1",
        "city": "Berlin",
        "postal_code": "10115",
        "country": "Germany"
      }
    ],
    "supervisor": "0192abc1-aaaa-7abc-8def-111111111111"
  },
  "term_references": [
    {
      "field_path": "status",
      "term_id": "019469a0-5678-7abc-8def-abcdef567893",
      "terminology_ref": "019469a0-1234-7abc-8def-abcdef123456",
      "matched_via": "value"
    },
    {
      "field_path": "country",
      "term_id": "019469a0-5678-7abc-8def-abcdef999042",
      "terminology_ref": "019469a0-1234-7abc-8def-abcdef999999",
      "matched_via": "value"
    }
  ],
  "references": [
    {
      "field_path": "supervisor",
      "reference_type": "document",
      "lookup_value": "0192abc1-aaaa-7abc-8def-111111111111",
      "version_strategy": "latest",
      "resolved": {
        "document_id": "0192abc1-aaaa-7abc-8def-111111111111",
        "identity_hash": "f5e6d7c8...",
        "template_id": "019469a0-cccc-7abc-8def-000000000001",
        "version": 1
      }
    }
  ],
  "file_references": [],
  "created_at": "2024-01-15T10:00:00Z",
  "created_by": "user:admin-001",
  "updated_at": "2024-02-20T14:30:00Z",
  "updated_by": "user:admin-001"
}
```

### Document Versioning

Documents use identity-based versioning with **stable document IDs**. The `document_id` remains the same across all versions; the `(document_id, version)` pair is the unique key.

When a document with the same identity_hash is submitted:

1. The Registry returns the existing `document_id` (composite key match on `{namespace, identity_hash, template_id}`)
2. The existing active document is deactivated
3. A new version is created with the same `document_id` and incremented version number

Documents without identity fields always get a fresh `document_id` (empty composite key — no dedup).

```
Document v1 (identity_hash: abc123)
    status: inactive
    document_id: 0192aaa...
    version: 1
    is_latest_version: false

Document v2 (identity_hash: abc123)
    status: active
    document_id: 0192aaa...    ← SAME document_id
    version: 2
    is_latest_version: true
```

---

## Registry Models

### Namespace

A logical partition for IDs to prevent collisions across systems. Each namespace can configure ID generation algorithms per entity type.

```python
class IdAlgorithmConfig(BaseModel):
    """Configuration for ID generation within a namespace."""

    algorithm: str = Field(
        default="uuid7",
        description="ID algorithm: uuid7 (default), uuid4, prefixed, nanoid, pattern, any"
    )
    prefix: str | None = Field(
        None,
        description="Prefix for 'prefixed' algorithm (e.g., 'TERM-', 'TPL-')"
    )
    pad: int = Field(
        default=6,
        description="Zero-padding width for 'prefixed' algorithm (e.g., PROD-0042)"
    )
    length: int = Field(
        default=21,
        description="Character length for 'nanoid' algorithm"
    )
    pattern: str | None = Field(
        None,
        description="Regex pattern for 'pattern' algorithm validation"
    )


class Namespace(BaseModel):
    """A logical partition in the Registry for ID isolation."""

    prefix: str = Field(
        ...,
        description="Unique namespace identifier (e.g., 'wip', 'dev', 'customer-abc')"
    )
    description: str = Field(default="")
    isolation_mode: Literal["open", "strict"] = Field(
        default="open",
        description="Outbound: open may reference any namespace; strict only itself and allowed_external_refs"
    )
    allowed_external_refs: list[str] = Field(
        default_factory=list,
        description="For strict mode, the other namespaces this namespace may reference"
    )
    inbound_references: Literal["closed", "open"] = Field(
        default="closed",
        description="Inbound: closed accepts references from other namespaces only from writers who can read it; 'wip' is always open"
    )
    id_config: dict[str, IdAlgorithmConfig] = Field(
        default_factory=dict,
        description="Per-entity-type ID algorithm config (omitted types default to UUID7)"
    )
    status: Literal["active", "archived", "locked"] = Field(default="active")
    created_at: datetime
    created_by: str
    updated_at: datetime | None = None
    updated_by: str | None = None
```

### WIP Default Namespace

The `wip` namespace is auto-created by `POST /initialize-wip` with an empty `id_config`, meaning all entity types default to **UUID7**:

| Entity Type | Default Algorithm | Example ID |
|-------------|-------------------|------------|
| `terminologies` | uuid7 | `019469a0-1234-7abc-8def-abcdef123456` |
| `terms` | uuid7 | `019469a0-5678-7abc-8def-abcdef567890` |
| `templates` | uuid7 | `019469a0-cccc-7abc-8def-000000000001` |
| `documents` | uuid7 | `0192abc1-def2-7abc-8def-123456789abc` |
| `files` | uuid7 | `019469a0-ffff-7abc-8def-000000000001` |

### Custom Namespace with Prefixed IDs

To create a namespace with prefixed IDs (or any other algorithm), configure `id_config` per entity type:

```bash
curl -X POST http://localhost:8001/api/registry/namespaces \
  -H "X-API-Key: dev_master_key_for_testing" \
  -H "Content-Type: application/json" \
  -d '{
    "prefix": "legacy-erp",
    "description": "Legacy ERP system with sequential IDs",
    "isolation_mode": "open",
    "id_config": {
      "terminologies": { "algorithm": "prefixed", "prefix": "TERM-", "pad": 6 },
      "terms": { "algorithm": "prefixed", "prefix": "T-", "pad": 6 },
      "templates": { "algorithm": "prefixed", "prefix": "TPL-", "pad": 6 },
      "documents": { "algorithm": "uuid7" },
      "files": { "algorithm": "prefixed", "prefix": "FILE-", "pad": 6 }
    }
  }'
```

Entity types omitted from `id_config` automatically default to UUID7. The available algorithms are:

| Algorithm | Description | Example |
|-----------|-------------|---------|
| `uuid7` | Time-ordered UUID (default) | `019469a0-1234-7abc-8def-abcdef123456` |
| `uuid4` | Random UUID | `550e8400-e29b-41d4-a716-446655440000` |
| `prefixed` | Sequential with user-chosen prefix | `PROD-000042` |
| `nanoid` | Compact random ID | `V1StGXR8_Z5jdHi6B-myT` |
| `pattern` | Regex-validated external ID | (matches provided pattern) |
| `any` | Accept any external ID | (no validation) |

**A `prefixed` prefix names one ID sequence on the install.** Every `entry_id`
is unique across the whole Registry, so a prefix may be used by only one
(namespace, entity type). A namespace write (create, upsert, import) is refused
before anything is stored when a prefix:

- is already used by another namespace, or by another entity type of the same
  namespace → `409`, naming the holder;
- is empty → `422`;
- ends in a digit → `422`. IDs are prefix + digits, so `DOC-00` and `DOC-` would
  both mint `DOC-000010`; with this rule, exact uniqueness is enough.

Re-sending a namespace's stored `id_config` unchanged is never refused, so
configs written before the rule keep working; the Registry logs any it finds
in conflict at startup.

### Registry Entry

A registry entry stores a canonical ID with its composite key and optional synonyms.

```python
class RegistryEntry(BaseModel):
    entry_id: str          # Canonical ID (e.g., UUID7)
    namespace: str         # Namespace this entry belongs to
    entity_type: str       # Entity type: terminologies, terms, templates, documents, files
    primary_composite_key: dict[str, Any]  # Original composite key
    primary_composite_key_hash: str        # Hash of the primary composite key
    synonyms: list[Synonym]               # Alternative composite keys
    search_values: list[str]              # Flattened string values from all composite keys
    status: str            # "reserved", "active", or "inactive"
    source_info: SourceInfo | None
    metadata: dict[str, Any]
```

**Auto-synonyms:** When entities are created, services automatically register a synonym composite key (e.g., `{"ns": "wip", "type": "terminology", "value": "STATUS"}` for a terminology with value "STATUS"). This enables universal synonym resolution — any API endpoint that accepts an entity ID can also accept the human-readable value. See `docs/api-conventions.md` for details.

**`search_values`** is a flat array containing all string values extracted from `primary_composite_key` and all `synonyms[].composite_key`. It is automatically rebuilt whenever synonyms are added, removed, or entries are merged. Merged/deprecated IDs are also added to `search_values`. This enables efficient value-based lookups — any string value from any composite key can be resolved to its canonical entry via a single indexed query.

**Example:**
```json
{
  "entry_id": "0192abc1-def2-7abc-8def-123456789abc",
  "namespace": "wip",
  "entity_type": "documents",
  "primary_composite_key": {
    "identity_hash": "abc123...",
    "template_id": "019469a0-cccc-7abc-8def-000000000001"
  },
  "synonyms": [
    {
      "namespace": "wip",
      "entity_type": "documents",
      "composite_key": { "external_id": "ERP-CUS-001" }
    }
  ],
  "search_values": ["ERP-CUS-001", "019469a0-cccc-7abc-8def-000000000001", "abc123..."]
}
```

---

## Event Models

Events are published to NATS and contain the **full document** (self-contained for reliable processing).

```python
class EventType(str, Enum):
    DOCUMENT_CREATED = "document.created"
    DOCUMENT_UPDATED = "document.updated"
    DOCUMENT_DELETED = "document.deleted"
    TEMPLATE_CREATED = "template.created"
    TEMPLATE_UPDATED = "template.updated"
    TEMPLATE_DELETED = "template.deleted"
    TEMPLATE_ACTIVATED = "template.activated"


class DocumentEvent(BaseModel):
    """An event published when a document changes."""

    event_type: EventType
    timestamp: datetime
    changed_by: str | None  # the identity that made the change
    document: dict  # the document's payload (see the example)
```

The subject is `wip.documents.<template_id>.<action>`. Events carry no id of
their own. A retried publish is deduplicated by JetStream: the producer sends
the same `Nats-Msg-Id` on every retry, and the stream drops a repeat within its
duplicate window; consumers do not deduplicate. A file event has
the same envelope with `file` in place of `document`, on
`wip.files.<file_id>.<action>`.

**Example Event:**
```json
{
  "event_type": "document.created",
  "timestamp": "2024-01-15T10:00:00Z",
  "changed_by": "apikey:app",
  "document": {
    "namespace": "wip",
    "document_id": "0192abc1-def2-7abc-8def-123456789abc",
    "template_id": "019469a0-cccc-7abc-8def-000000000001",
    "template_value": "PERSON",
    "version": 1,
    "status": "active",
    "data": {
      "first_name": "Alice",
      "email": "alice@example.com"
    },
    "term_references": []
  }
}
```

**Why full document in events:**
- Self-contained: Sync worker doesn't need to fetch from source
- No race conditions: Document state at event time is captured
- Simpler processing: Just transform and upsert

---

## Identity Hash Algorithm

The identity hash determines whether a newly submitted document is a new entity or a new version of an existing entity.

> **Canonical source:** the algorithm below mirrors `libs/wip-auth/src/wip_auth/document_identity.py`. The contract test at `libs/wip-auth/tests/test_document_identity_contract.py` pins this doc's worked-example digest to the library's output — if the algorithm changes, the test fails and this section must be updated in the same change (CASE-402).

```python
import hashlib
import json

def compute_identity_hash(
    data: dict[str, Any],
    identity_fields: list[str]
) -> str:
    """
    Compute a deterministic hash from identity fields.

    Algorithm:
    1. Extract identity values into a dict keyed by field name.
    2. JSON-serialize with sort_keys=True, no extra whitespace, ASCII escapes,
       and default=str for non-JSON types (datetime, UUID, etc.).
    3. SHA-256 hash the UTF-8 bytes of the canonical string.
    4. Return hex digest.
    """
    # Every identity field must be present and non-null (they are mandatory);
    # a missing or null value raises rather than hashing an empty slot.
    identity_values = {}
    for f in identity_fields:
        v = data.get(f)
        if v is None:
            raise ValueError(f"Identity field '{f}' is missing or null")
        identity_values[f] = v

    canonical = json.dumps(
        identity_values,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=str,
    )

    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
```

**Example:**
```python
data = {
    "first_name": "Alice",
    "email": "alice@example.com"
}
identity_fields = ["email"]

# Canonical string: '{"email":"alice@example.com"}'
hash = compute_identity_hash(data, identity_fields)
# → "9327398c303b9282f3826f9d3a65a17c63d720e4ce06651dad2b3edfa2892697"
```

> **Note:** Two identity-hash functions exist (separate methods, not modes of one):
> - **`compute_identity_hash(data, identity_fields)`** — standard. Values pass through the JSON encoder with `default=str` for non-JSON types.
> - **`compute_normalized_hash(data, identity_fields)`** — case-insensitive variant. Strings are stripped and lowercased before JSON serialization (lists/dicts recursively normalized). Used when callers need case-insensitive identity matching. Called explicitly; not selected by a flag.

### The resolved-referent feed rule

The algorithm above is only half the contract — the other half is **what feeds it**. An identity field that is term- or reference-typed contributes the canonical ID of what it **resolves to**, never the submitted spelling:

| Identity field type | Feeds the hash |
|---|---|
| `term` (with `terminology_ref`) | the resolved `term_id` |
| `reference` / `reference_type: document` | the referent's `document_id` |
| `reference` / `reference_type: term` | the resolved `term_id` |
| `reference` / `reference_type: terminology` | the `terminology_id` |
| `reference` / `reference_type: template` | the `template_id` |
| array of term / reference items | element-wise, same rules (`field[i]`) |
| a dotted path into an object field (`address.country`) | by the leaf field's type in the nested template, same rules |
| everything else (string, number, date, …) | the submitted value, as before |

Every alias, case variant or synonym of one referent therefore yields **one identity** — two writers naming the same term by different aliases update one document instead of forking two. Case sensitivity is decided by the vocabulary, not the hasher: if a terminology treats `Foo` and `foo` as two terms, they resolve to two IDs and stay distinct.

The rule is **fail-closed**: a write whose referent identity field cannot be resolved (Def-Store or Registry unreachable) is rejected rather than hashed from the spelling — an unresolvable identity is no identity, and hashing the spelling would fork the document on a later, resolvable write. Non-identity term fields follow the same rule: a term value Def-Store cannot check is never written — no validation, no storage — and the write is refused as an outage (`dependency_unavailable`, `details.dependency: def-store`) instead of being admitted with a warning and no `term_id`.

**Worked example (feed rule):** `app` is a term identity field on `KB_APP`; both `"ClinTrial"` and its alias `"clintrial"` resolve to term `01999999-0000-7000-8000-000000000001`:

```python
# Feed: {"app": "01999999-0000-7000-8000-000000000001"} — the term_id, not the spelling.
# Canonical string: '{"app":"01999999-0000-7000-8000-000000000001"}'
# → "73c1010376586438c3e0ea72e858ea2cfe0637b3caedc8d1798ae475ac684f98"  (both spellings)
```

External computers of the hash apply the same feed: `wip_auth.document_identity` exposes `resolved_identity_values(data, identity_fields, template_fields, term_references, references, referent_paths)` (and the composable `referent_identity_fields` / `build_referent_resolutions` / `substitute_resolved_referents`). A document's stored `term_references` / `references[]` arrays carry the resolved IDs, so the feed is recomputable offline from stored state.

Which identity paths are referents is recorded on the template: every non-draft version carries the server-owned `referent_identity_paths`, worked out by the template store when the version is written (the resolved `identity_fields` and fields, and each nested template at its pinned `template_ref_version`). Pass it as `referent_paths`. Without it, a path is classified by its top-level field, which is exact for every path without a dot; a dotted path into a nested template is refused (`ValueError`), because it cannot be classified from the top-level fields and a guess could fork the document.

Decided platform-wide in DECISION-2 (2026-10-02); implemented via CASE-847. No spelling-sensitive opt-out exists.

**Namespace scoping:** The identity hash itself covers only the identity field values. However, uniqueness is enforced per-namespace because the Registry's composite key includes `{namespace, identity_hash, template_id}`. This means two documents in different namespaces can share the same identity hash but receive different `document_id`s.

---

## API Response Models

### Paginated Response

```python
class PaginatedResponse(BaseModel, Generic[T]):
    """Paginated list response."""

    items: list[T]
    total: int
    page: int
    page_size: int
    pages: int  # ceil(total / page_size)
    next_cursor: str | None = None  # cursor mode only: start with cursor=start
```

`pages` is 0 for an empty result. Cursor mode (`GET /documents?cursor=start`,
then each page's `next_cursor`) reports `total: -1` and `pages: 0`.

### Validation Result

```python
class ValidationResponse(BaseModel):
    """Result of document validation, as /validate, /validate-bulk and
    /validate-candidate return it."""

    valid: bool
    errors: list[dict] = []       # [{field, code, message, details}]
    warnings: list[str] = []
    identity_hash: str | None = None
    template_version: int | None = None
    term_references: list[dict] = []   # [{field_path, term_id, terminology_ref, matched_via}]
    references: list[dict] = []        # [{field_path, reference_type, resolved: {...}}]
    file_references: list[dict] = []   # [{field_path, file_id, filename, ...}]
```

### Error Codes

These are the per-field validation codes carried in `ValidationResponse.errors[].code`
(all lowercase). They are distinct from the operation-level `error_code` a create or
PATCH returns for the write as a whole (e.g. `validation_failed`, `append_only`,
`concurrency_conflict`, `reference_violation` — see the PATCH error codes in
`api-conventions.md`); the codes below pinpoint *which field* failed and why.

**Structure & template**

| Code | Description |
|------|-------------|
| `invalid_structure` | Document data is not an object ("must be a dictionary") |
| `non_finite_number` | A number anywhere in the data is NaN or ±Infinity |
| `template_not_found` | The document's template does not exist, or a nested (`template_ref`) or array-item (`array_template_ref`) template it declares |
| `template_inactive` | The template version is deactivated |
| `template_error` | The template could not be fetched/resolved |
| `template_unresolvable` | The template exists but its inheritance chain cannot be resolved |
| `unknown_field` | A field is not declared in the template schema |

**Presence**

| Code | Description |
|------|-------------|
| `required` | A mandatory field is missing |
| `null_value` | A field is present but null where a value is required |
| `identity_error` | An identity field is missing or null |
| `identity_resolution_failed` | A term or reference identity field could not be resolved (fail-closed: the identity hash is never computed from the spelling) |

**Type & value constraints**

| Code | Description |
|------|-------------|
| `invalid_type` | Field value has the wrong type |
| `min_length` | String is shorter than `min_length` |
| `max_length` | String is longer than `max_length` |
| `pattern` | String does not match the field's regex `pattern` |
| `invalid_enum` | Value is not one of the field's allowed `enum` values; a declared empty `enum` admits nothing |
| `minimum` | Numeric value is below `minimum` |
| `maximum` | Numeric value is above `maximum` |

**Semantic types**

| Code | Description |
|------|-------------|
| `invalid_email` | Value is not a valid email address |
| `invalid_url` | Value is not a valid URL |
| `invalid_latitude` | Value is not a valid latitude |
| `invalid_longitude` | Value is not a valid longitude |
| `invalid_percentage` | Value is not a valid percentage |
| `invalid_duration` | Value is not a valid duration |
| `invalid_duration_unit` | The duration unit is not recognized |
| `invalid_geo_point` | Value is not a valid geo_point |

**Terms**

| Code | Description |
|------|-------------|
| `invalid_term` | Value is not valid for the field's terminology |
| `invalid_term_reference` | Term value not found in the allowed terminologies |
| `ambiguous_term` | An identity field's value is a name several terms bear (an ordinary field resolves to the first bearer with a warning) |
| `invalid_terminology_reference` | The referenced terminology was not found; the message names where it was searched — the document's own namespace for a bare value, the prefix an `ns:VALUE` names, none for a canonical id in UUID7 form — and, for a bare value, how to name another namespace's copy |

**References**

| Code | Description |
|------|-------------|
| `invalid_reference_type` | The field's `reference_type` is invalid |
| `invalid_reference_value` | The reference value could not be resolved |
| `invalid_reference_template` | Referenced document's template is not in the allowed `target_templates` |
| `invalid_template_reference` | The referenced template was not found |
| `reference_not_found` | The referenced document does not exist |
| `ambiguous_reference` | The value names several documents the field's `target_templates` allow, or a `target_templates` entry names several templates — the details list the candidates. It is also the answer of a `reference_type: "terminology"` field whose value names several terminologies: def-store's 409 is narrowed to the candidates the writer may reference, and no candidate list travels in `details` |
| `reference_check_failed` | The reference could not be checked for a reason other than an outage (an outage is `dependency_unavailable` on the write); the reference is never written unchecked |
| `missing_endpoint_constraint` | An edge type's `source_ref` / `target_ref` has no endpoint constraint to check against |

**Files**

| Code | Description |
|------|-------------|
| `invalid_file` | File reference failed validation (type/size/etc.) |
| `file_validation_error` | The file field could not be validated |
| `max_files` | A multi-file field holds more files than its `file_config.max_files`, or an array-of-files field more than its `array_file_config.max_files` |

**Cross-field rules**

| Code | Description |
|------|-------------|
| `conditional_required` | A `CONDITIONAL_REQUIRED` rule was violated |
| `conditional_value` | A `CONDITIONAL_VALUE` rule was violated |
| `dependency` | A `DEPENDENCY` rule was violated |
| `mutual_exclusion` | A `MUTUAL_EXCLUSION` rule was violated |
| `pattern` | A `PATTERN` rule was violated (same code as the field-level `pattern`) |
| `range` | A `RANGE` rule was violated: the target is not a number within its bounds |
| `invalid_rule` | A template rule cannot be evaluated (stored before template-store refused its shape); the details name `rule_index` and `rule_type` |
