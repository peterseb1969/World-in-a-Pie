"""
Transformer - Converts documents to flat PostgreSQL rows.

Responsibilities:
- Flatten nested objects into prefixed columns
- Handle arrays (expand to multiple rows or store as JSON)
- Map term fields to value + term_id columns
- Handle semantic types (duration → _seconds, geo_point → _lat/_lon)
- Preserve original JSON for complex queries
"""

import contextlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any, ClassVar

from .models import ReportingConfig, SemanticType
from .schema_manager import REVISION_COLUMN, SchemaManager

logger = logging.getLogger(__name__)


# Markdown preprocessing for full-text indexing. Runs in Python at sync
# time before the GENERATED tsvector column tokenises. Goal: feed
# to_tsvector plain prose, not link/heading/bullet syntax. **Code-block
# contents are preserved** — fences are stripped but the code itself
# stays so a search for `tsvector` finds it inside code samples (this is
# a deliberate v1 design call from the FTS fireside).
_MD_HEADING = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+", re.MULTILINE)
_MD_CODE_FENCE = re.compile(r"^[ \t]{0,3}```[^\n]*\n", re.MULTILINE)
_MD_CODE_FENCE_CLOSE = re.compile(r"\n[ \t]{0,3}```[ \t]*$", re.MULTILINE)
_MD_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MD_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]+\)")
_MD_BOLD = re.compile(r"\*\*([^*\n]+)\*\*")
_MD_ITALIC = re.compile(r"(?<!\*)\*([^*\n]+)\*(?!\*)")
_MD_BOLD_UNDER = re.compile(r"__([^_\n]+)__")
_MD_ITALIC_UNDER = re.compile(r"(?<!_)_([^_\n]+)_(?!_)")
_MD_BULLET = re.compile(r"^[ \t]{0,3}[-*+][ \t]+", re.MULTILINE)
_MD_NUMBERED = re.compile(r"^[ \t]{0,3}\d+\.[ \t]+", re.MULTILINE)
_MD_BLOCKQUOTE = re.compile(r"^[ \t]{0,3}>[ \t]?", re.MULTILINE)
_MD_HR = re.compile(r"^[ \t]{0,3}(-{3,}|\*{3,}|_{3,})[ \t]*$", re.MULTILINE)


def _strip_md(text: str | None) -> str | None:
    """Strip common markdown syntax for full-text-search preprocessing.

    Preserves code-block contents (fence delimiters removed, code kept).
    Replaces links/images with their visible text. Removes inline
    formatting markers (bold, italic, headings, bullets, blockquotes).

    Returns the original input verbatim if not a string. None passes
    through as None.
    """
    if text is None:
        return None
    if not isinstance(text, str):
        return text
    if not text:
        return text

    s = text
    # Code fences: drop the fence lines but keep the code between them.
    s = _MD_CODE_FENCE.sub("", s)
    s = _MD_CODE_FENCE_CLOSE.sub("", s)
    # Images first (so the !\[ doesn't get caught by the link rule).
    s = _MD_IMAGE.sub(r"\1", s)
    # Links: keep visible text, drop URL.
    s = _MD_LINK.sub(r"\1", s)
    # Inline code: keep contents.
    s = _MD_INLINE_CODE.sub(r"\1", s)
    # Emphasis markers.
    s = _MD_BOLD.sub(r"\1", s)
    s = _MD_BOLD_UNDER.sub(r"\1", s)
    s = _MD_ITALIC.sub(r"\1", s)
    s = _MD_ITALIC_UNDER.sub(r"\1", s)
    # Block-level prefixes.
    s = _MD_HEADING.sub("", s)
    s = _MD_BULLET.sub("", s)
    s = _MD_NUMBERED.sub("", s)
    s = _MD_BLOCKQUOTE.sub("", s)
    s = _MD_HR.sub("", s)
    return s


# Time unit factors for computing duration seconds
# These match the _TIME_UNITS terminology in Def-Store
TIME_UNIT_FACTORS = {
    "seconds": 1,
    "second": 1,
    "sec": 1,
    "s": 1,
    "minutes": 60,
    "minute": 60,
    "min": 60,
    "m": 60,
    "hours": 3600,
    "hour": 3600,
    "hr": 3600,
    "h": 3600,
    "days": 86400,
    "day": 86400,
    "d": 86400,
    "weeks": 604800,
    "week": 604800,
    "wk": 604800,
    "w": 604800,
}


def term_name_rows(term: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize a term payload's names into term_names row dicts.

    Reads the structured `names` list (def-store's unified naming model).
    A payload from an older def-store carries only the flat `aliases`
    list; those arrive as untyped names, so the table never goes empty
    across a version skew.
    """
    names = term.get("names")
    if names is None:
        names = [{"value": a} for a in term.get("aliases", []) if a]
    return [
        {
            "value": n["value"],
            "type": n.get("type"),
            "language": n.get("language"),
            "source": n.get("source"),
            "preferred": bool(n.get("preferred", False)),
        }
        for n in names
        if n.get("value")
    ]


def write_counter(document: dict[str, Any]) -> int:
    """A document's write counter: its revision when the store sends one
    (an in-place overwrite moves it, not the version), else its version."""
    return int(document.get("revision") or document.get("version") or 1)


def _parse_datetime(value: Any) -> datetime | None:
    """Parse ISO datetime string to an aware datetime.

    Document-store accepts a datetime without an offset. Bound naive to a
    TIMESTAMPTZ column, PostgreSQL would read it in the session's TimeZone,
    so the stored instant would depend on server configuration; it is read
    as UTC instead, the platform's convention for timestamps.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            # Handle ISO format with timezone
            if value.endswith('Z'):
                value = value[:-1] + '+00:00'
            parsed = datetime.fromisoformat(value)
        except ValueError:
            logger.warning(f"Failed to parse datetime: {value}")
            return None
    else:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _parse_date(value: Any) -> date | None:
    """Parse ISO date string to date object."""
    if value is None:
        return None
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            logger.warning(f"Failed to parse date: {value}")
            return None
    return None


# Event enrichment on a relationship document's data: not template fields.
_RELATIONSHIP_ENRICHMENT = (
    "source_ref_resolved", "target_ref_resolved",
    "source_template_value", "target_template_value",
)


def _text_id(value: Any) -> str | None:
    """A non-empty string, else None: an id column holds an id, never a dict
    or an empty stand-in for one."""
    return value if isinstance(value, str) and value else None


def _resolved_reference_id(document: dict[str, Any], field: str) -> str | None:
    """The canonical id this document's `references` array resolved for the
    endpoint field, when it carries one."""
    for ref in document.get("references") or []:
        if isinstance(ref, dict) and ref.get("field_path") == field:
            resolved = ref.get("resolved")
            return _text_id(resolved.get("document_id") if isinstance(resolved, dict) else None)
    return None


# The key of `resolved` that holds the canonical id, by reference type.
_RESOLVED_ID_KEYS = {
    "document": "document_id",
    "term": "term_id",
    "terminology": "terminology_id",
    "template": "template_id",
}


def _top_level_resolution(ref: Any) -> tuple[str, str] | None:
    """(field, canonical id) of one entry of a `references` array, when it is
    a top-level single reference that carries its resolved id."""
    if not isinstance(ref, dict):
        return None
    path = ref.get("field_path")
    resolved = ref.get("resolved")
    key = _RESOLVED_ID_KEYS.get(ref.get("reference_type") or "")
    if not (isinstance(path, str) and key and isinstance(resolved, dict)):
        return None
    if "." in path or "[" in path:
        return None
    ref_id = _text_id(resolved.get(key))
    return (path, ref_id) if ref_id else None


def _resolved_ids_by_field(document: dict[str, Any]) -> dict[str, str]:
    """{field: canonical id} for each top-level single reference in the
    document's `references` array. An array item ("towns[0]") or a reference
    inside an object field ("address.country") has no column of its own; it
    stays in references_json."""
    found = (_top_level_resolution(ref) for ref in document.get("references") or [])
    return dict(pair for pair in found if pair)


def _endpoint_ref_id(document: dict[str, Any], data: dict[str, Any], field: str) -> str | None:
    """The canonical document_id of an edge endpoint, or None when nothing says.

    Two producers reach this column and they carry the fact in different places:
    an event's payload is enriched with `data.<field>_resolved`, while a batch
    read has no enrichment but the document's own `references` array, whose
    `resolved.document_id` is the same id. Neither path may fall back to the
    stored value blindly: an endpoint written as a business key stores a dict,
    which is no id and would lose the row on insert, and any other spelling is a
    synonym whose id the columns are supposed to hold.
    """
    enriched = _text_id(data.get(f"{field}_resolved"))
    if enriched:
        return enriched
    return _resolved_reference_id(document, field) or _text_id(data.get(field))


@dataclass
class _FieldMaps:
    """What a template's fields tell the transform: each field's type, its
    semantic type, and which file fields are single or multiple."""

    types: dict[str, str] = field(default_factory=dict)
    semantic: dict[str, SemanticType] = field(default_factory=dict)
    single_file: set[str] = field(default_factory=set)
    multiple_file: set[str] = field(default_factory=set)


def _template_field_maps(template: dict[str, Any]) -> _FieldMaps:
    """The template's field maps. File-field multiplicity decides the column
    shape, mirroring the schema_manager DDL: multiple -> one bare JSONB
    column; single -> three columns (<name>_file_id/_filename/_content_type),
    NO bare column at all."""
    maps = _FieldMaps()
    for f in template.get("fields", []):
        maps.types[f["name"]] = f.get("type", "string")
        if f.get("semantic_type"):
            with contextlib.suppress(ValueError):
                maps.semantic[f["name"]] = SemanticType(f["semantic_type"])
        if f.get("type") == "file":
            if (f.get("file_config") or {}).get("multiple"):
                maps.multiple_file.add(f["name"])
            else:
                maps.single_file.add(f["name"])
    return maps


def _term_references_by_field(refs: list[dict[str, Any]]) -> dict[str, Any]:
    """{field_path: term_id} from the document's term references; an indexed
    path ("languages[0]") collects a list under its base path. A reference
    without a path or a term id is ignored."""
    by_field: dict[str, Any] = {}
    for ref in refs:
        field_path = ref.get("field_path", "")
        term_id = ref.get("term_id", "")
        if not (field_path and term_id):
            continue
        if "[" in field_path:
            by_field.setdefault(field_path.split("[")[0], []).append(term_id)
        else:
            by_field[field_path] = term_id
    return by_field


def _term_id_columns(term_references: dict[str, Any], fields: _FieldMaps) -> dict[str, Any]:
    """The term references that get a <field>_term_id column. A reference
    field of reference_type term is in term_references too, but its table has
    no such column: its term id is in <field>_ref_id. Emitting the key would
    fail the INSERT and lose the row."""
    return {k: v for k, v in term_references.items() if fields.types.get(k) != "reference"}


def _file_references_by_field(refs: list[dict[str, Any]]) -> dict[str, Any]:
    """{field_path: reference} from the document's file references; an
    indexed path ("attachments[0]") collects a list under its base path. A
    reference without a path is ignored."""
    by_field: dict[str, Any] = {}
    for ref in refs:
        field_path = ref.get("field_path", "")
        if not field_path:
            continue
        if "[" in field_path:
            by_field.setdefault(field_path.split("[")[0], []).append(ref)
        else:
            by_field[field_path] = ref
    return by_field


class DocumentTransformer:
    """Transforms documents into flat row(s) for PostgreSQL."""

    # The system columns data fields must not take (the schema manager's,
    # so DDL and rows prefix the same names); per transform, by usage.
    SYSTEM_COLUMNS: ClassVar[frozenset[str]] = SchemaManager.SYSTEM_COLUMNS

    def __init__(self, config: ReportingConfig | None = None):
        self.config = config or ReportingConfig()
        self._system: frozenset[str] = SchemaManager.SYSTEM_COLUMNS

    def _safe_column_name(self, name: str) -> str:
        """Return safe PostgreSQL column name.

        Dots become underscores (dots are table.column separators in SQL).
        System column names get a 'data_' prefix to avoid conflicts.
        """
        name = name.replace(".", "_")
        if name in self._system:
            return f"data_{name}"
        return name

    def _flatten_object(
        self,
        obj: dict[str, Any],
        prefix: str = "",
        term_references: dict[str, Any] | None = None,
        flatten_nested: bool = False,
        field_types: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """
        Process object into columns, optionally flattening nested objects.

        By default (flatten_nested=False), nested objects are stored as JSONB
        to match the schema_manager behavior. Set flatten_nested=True to get
        prefixed columns like address_street, address_city.

        Example (flatten_nested=False):
            {"address": {"street": "Main St", "city": "NYC"}}
            →
            {"address": '{"street": "Main St", "city": "NYC"}'}

        Example (flatten_nested=True):
            {"address": {"street": "Main St", "city": "NYC"}}
            →
            {"address_street": "Main St", "address_city": "NYC"}
        """
        result = {}
        term_refs = term_references or {}

        for key, value in obj.items():
            full_key = f"{prefix}{key}" if prefix else key
            # Use safe column name to avoid conflicts with system columns
            safe_key = self._safe_column_name(full_key)

            if isinstance(value, dict):
                if flatten_nested:
                    # Recursively flatten nested objects
                    nested = self._flatten_object(
                        value, f"{full_key}_", term_refs.get(key, {}), flatten_nested=True,
                        field_types=field_types,
                    )
                    result.update(nested)
                else:
                    # Store nested objects as JSON (matches schema_manager JSONB columns)
                    result[safe_key] = json.dumps(value)
            elif isinstance(value, list):
                # Store arrays as JSON (row expansion handled separately)
                result[safe_key] = json.dumps(value)
            else:
                # Convert date/datetime strings using declared field types
                if isinstance(value, str) and field_types:
                    ft = field_types.get(key)
                    if ft == "date":
                        parsed_date = _parse_date(value)
                        if parsed_date:
                            value = parsed_date
                    elif ft == "datetime":
                        parsed_dt = _parse_datetime(value)
                        if parsed_dt:
                            value = parsed_dt

                result[safe_key] = value

                # Check for term reference
                if key in term_refs:
                    result[f"{safe_key}_term_id"] = term_refs[key]
                elif full_key in term_refs:
                    result[f"{safe_key}_term_id"] = term_refs[full_key]

        return result

    def _expand_arrays(
        self,
        base_row: dict[str, Any],
        data: dict[str, Any],
        term_references: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """
        One row per document: arrays are not expanded into rows.

        The reporting config's flatten_arrays / max_array_elements are
        accepted but not implemented: the schema stores arrays as JSONB
        columns, not as separate rows, and the full data is always available
        in data_json and term_references_json.
        """
        # Currently we don't expand arrays because:
        # 1. Schema stores arrays as JSONB, not individual columns per element
        # 2. Array term_id columns don't exist in the schema
        # 3. Full data is preserved in data_json and term_references_json
        # To enable array expansion, the schema_manager needs to be updated to
        # create the necessary columns (which requires knowing array structure ahead of time)
        return [base_row]

    def _process_semantic_types(
        self,
        row: dict[str, Any],
        data: dict[str, Any],
        term_references: dict[str, Any],
        semantic_types: dict[str, "SemanticType"],
    ) -> None:
        """
        Process semantic types and populate additional columns.

        For duration fields:
        - Computes {name}_seconds from value * factor
        - Sets {name}_unit_term_id from term_references

        For geo_point fields:
        - Extracts {name}_latitude and {name}_longitude
        """
        for field_name, semantic_type in semantic_types.items():
            value = data.get(field_name)
            if value is None:
                continue

            safe_name = self._safe_column_name(field_name)

            if semantic_type == SemanticType.DURATION:
                self._process_duration(row, safe_name, value, term_references)

            elif semantic_type == SemanticType.GEO_POINT:
                self._process_geo_point(row, safe_name, value)

    def _process_duration(
        self,
        row: dict[str, Any],
        col_name: str,
        value: dict[str, Any],
        term_references: dict[str, Any],
    ) -> None:
        """Process duration semantic type."""
        if not isinstance(value, dict):
            return

        duration_value = value.get("value")
        unit = value.get("unit")

        # The base column is already set as JSONB by _flatten_object
        # Just need to add _seconds and _unit_term_id columns

        # Compute normalized seconds
        if duration_value is not None and unit:
            # Look up unit factor (case-insensitive)
            factor = TIME_UNIT_FACTORS.get(str(unit).lower())
            if factor:
                row[f"{col_name}_seconds"] = duration_value * factor
            else:
                # Unknown unit - try to compute anyway using original value
                logger.warning(f"Unknown duration unit: {unit}")
                row[f"{col_name}_seconds"] = None
        else:
            row[f"{col_name}_seconds"] = None

        # Get unit term_id from term_references
        # The term reference path for duration unit is "{field_name}.unit"
        unit_ref_path = f"{col_name}.unit"
        unit_term_id = term_references.get(unit_ref_path)
        row[f"{col_name}_unit_term_id"] = unit_term_id

    def _process_geo_point(
        self,
        row: dict[str, Any],
        col_name: str,
        value: dict[str, Any],
    ) -> None:
        """Process geo_point semantic type."""
        if not isinstance(value, dict):
            return

        # The base column is already set as JSONB by _flatten_object
        # Just need to add _latitude and _longitude columns

        lat = value.get("latitude")
        lon = value.get("longitude")

        row[f"{col_name}_latitude"] = lat if isinstance(lat, (int, float)) else None
        row[f"{col_name}_longitude"] = lon if isinstance(lon, (int, float)) else None

    def transform(
        self,
        document: dict[str, Any],
        template: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """
        Transform a document into one or more flat rows.

        Args:
            document: Full document from Document Store including:
                - document_id
                - template_id
                - version
                - status
                - identity_hash
                - data (the actual document content)
                - term_references
                - file_references
                - references (every resolved reference)
                - created_at, created_by, updated_at, updated_by
            template: Template definition (required for field type resolution)

        Returns:
            List of flat row dictionaries ready for PostgreSQL insert/upsert
        """
        data = document.get("data", {})
        term_references_list = document.get("term_references", [])
        file_references_list = document.get("file_references", [])
        fields = _template_field_maps(template)
        term_references = _term_references_by_field(term_references_list)
        term_id_columns = _term_id_columns(term_references, fields)
        file_references = _file_references_by_field(file_references_list)

        base_row = self._system_columns(document)
        # Relationship templates carry extra resolution metadata in the
        # event-payload data (source_ref_resolved, target_ref_resolved,
        # source_template_value, target_template_value). These are NOT
        # template fields — they're event enrichment — so they are kept out
        # of the flatten step or the row would get columns the table lacks.
        is_relationship = template.get("usage") == "relationship"
        self._system = SchemaManager.system_columns(template.get("usage") or "entity")
        flatten_input = data
        if is_relationship:
            flatten_input = {k: v for k, v in data.items() if k not in _RELATIONSHIP_ENRICHMENT}
        base_row.update(self._flatten_object(
            flatten_input, "", term_id_columns, field_types=fields.types,
        ))

        # Single-file fields have no bare column — the DDL creates the
        # three-column form instead. The generic flatten just emitted the
        # raw data value under the bare name; drop it, or the INSERT
        # references a column that does not exist and the row is lost.
        for name in fields.single_file:
            base_row.pop(self._safe_column_name(name), None)

        if fields.semantic:
            self._process_semantic_types(base_row, data, term_references, fields.semantic)
        self._add_term_id_columns(base_row, term_id_columns)
        self._add_reference_id_columns(base_row, document, fields)
        self._add_file_columns(base_row, file_references, fields)
        self._add_search_columns(base_row, template, data)

        # Store original JSON
        base_row["data_json"] = json.dumps(data)
        base_row["term_references_json"] = json.dumps(term_references_list)
        base_row["file_references_json"] = json.dumps(file_references_list)
        base_row["references_json"] = json.dumps(document.get("references") or [])

        # Relationship templates carry source_ref_id and target_ref_id columns
        # holding the canonical document_id of each endpoint — from the event's
        # enrichment, or from the document's references array on a batch read
        # (see _endpoint_ref_id). A row with neither keeps its raw string ref,
        # which still joins against documents whose document_id equals it.
        if is_relationship:
            base_row["source_ref_id"] = _endpoint_ref_id(document, data, "source_ref")
            base_row["target_ref_id"] = _endpoint_ref_id(document, data, "target_ref")

        # Expand arrays if configured
        return self._expand_arrays(base_row, data, term_references)

    def _system_columns(self, document: dict[str, Any]) -> dict[str, Any]:
        """The row's system columns, and its metadata columns when the
        config includes them."""
        row = {
            "document_id": document["document_id"],
            "namespace": document["namespace"],
            "template_id": document["template_id"],
            "template_version": document.get("template_version", 1),
            "version": document.get("version", 1),
            # The write counter upserts compare: revision when the store
            # sends one (an in-place overwrite moves it, not the version).
            REVISION_COLUMN: write_counter(document),
            "status": document.get("status", "active"),
            "identity_hash": document.get("identity_hash", ""),
        }
        if self.config.include_metadata:
            row.update({
                "created_at": _parse_datetime(document.get("created_at")),
                "created_by": document.get("created_by"),
                "updated_at": _parse_datetime(document.get("updated_at")),
                "updated_by": document.get("updated_by"),
            })
        return row

    def _add_term_id_columns(self, row: dict[str, Any], term_references: dict[str, Any]) -> None:
        """A <field>_term_id column for each top-level single term reference
        the flatten step did not already write.

        A dotted path is a term inside an object field ("one.kind"); the DDL
        stores the whole object as one JSONB column and declares no
        "<path>_term_id" column for it, so emitting one makes the INSERT fail
        and the row is lost. Its term_id stays available in
        term_references_json. (A duration's "<field>.unit" is written by
        _process_duration.)
        """
        for field_path, term_id in term_references.items():
            if "." in field_path or isinstance(term_id, (list, dict)):
                continue
            col_name = f"{self._safe_column_name(field_path)}_term_id"
            if col_name not in row:
                row[col_name] = term_id

    def _add_reference_id_columns(
        self, row: dict[str, Any], document: dict[str, Any], fields: _FieldMaps,
    ) -> None:
        """A <field>_ref_id column for each top-level reference field: the
        canonical id the value resolved to, or None when the document carries
        no resolution for it. Written for every reference field, so a row
        rewritten without the reference does not keep the old id."""
        resolved = _resolved_ids_by_field(document)
        for name, field_type in fields.types.items():
            if field_type == "reference" and name not in fields.semantic:
                row[f"{self._safe_column_name(name)}_ref_id"] = resolved.get(name)

    def _add_file_columns(
        self, row: dict[str, Any], file_references: dict[str, Any], fields: _FieldMaps,
    ) -> None:
        """The file columns of each file reference.

        Branches on the TEMPLATE's declared multiplicity (the same thing the
        DDL branched on), not on the reference payload's shape — a lone
        indexed ref on a multiple field arrives as a one-element list, and a
        shape-based branch would write three columns the table doesn't have.
        A field this template version does not declare (a ref from an older
        data shape) keeps the shape-based columns.
        """
        for field_path, file_ref in file_references.items():
            safe_field = self._safe_column_name(field_path)
            refs = file_ref if isinstance(file_ref, list) else [file_ref]
            if field_path in fields.multiple_file:
                multiple = True
            elif field_path in fields.single_file:
                multiple = False
            else:
                multiple = isinstance(file_ref, list)
            if multiple:
                row[safe_field] = json.dumps(refs)
            else:
                row[f"{safe_field}_file_id"] = refs[0].get("file_id")
                row[f"{safe_field}_filename"] = refs[0].get("filename")
                row[f"{safe_field}_content_type"] = refs[0].get("content_type")

    def _add_search_columns(
        self, row: dict[str, Any], template: dict[str, Any], data: dict[str, Any],
    ) -> None:
        """<field>_search, the markdown-stripped value, for each
        full-text-indexed string field. The schema_manager creates a
        GENERATED tsvector column from it — the tsvector itself is not
        written. Only top-level string fields are eligible (the validator at
        template creation enforces type=string)."""
        for f in template.get("fields", []):
            if not f.get("full_text_indexed") or f.get("type") != "string":
                continue
            raw = data.get(f["name"])
            search_col = f"{self._safe_column_name(f['name'])}_search"
            row[search_col] = _strip_md(raw) if isinstance(raw, str) else None

    def generate_upsert_sql(
        self,
        table_name: str,
        row: dict[str, Any],
        strategy: str = "latest_only",
    ) -> tuple[str, list[Any]]:
        """
        Generate an UPSERT SQL statement for a row.

        Args:
            table_name: Target PostgreSQL table — the schema-qualified,
                quote-safe reference (e.g. ``"clinicA"."doc_patient"``) as
                returned by ``SchemaManager.qualified_name`` / the ensure_*
                helpers. Interpolated verbatim; not re-quoted here.
            row: Flattened row dictionary
            strategy: "latest_only" (upsert) or "all_versions" (insert)

        Returns:
            Tuple of (sql_string, parameter_values)
        """
        # Row keys come from template field names and document data keys:
        # validate each before it is quoted into the statement.
        columns = [SchemaManager._safe_column(col) for col in row]
        placeholders = [f"${i+1}" for i in range(len(columns))]
        values = list(row.values())

        # Quote column names to handle reserved words
        quoted_columns = [f'"{col}"' for col in columns]

        # A row is replaced only by a later write: a higher revision (a
        # versioned:false overwrite keeps its version and moves its
        # revision; a new version moves both). A row written before the
        # revision column existed reads as its version.
        newer = (
            f'COALESCE({table_name}."{REVISION_COLUMN}", {table_name}.version) '
            f'< EXCLUDED."{REVISION_COLUMN}"'
        )
        if strategy == "latest_only":
            key = "document_id"
            keys = {"document_id"}
        else:
            # all_versions: one row per (document_id, version)
            key = "document_id, version"
            keys = {"document_id", "version"}
        update_clause = ", ".join(
            f'"{col}" = EXCLUDED."{col}"' for col in columns if col not in keys
        )
        sql = f"""
            INSERT INTO {table_name} ({', '.join(quoted_columns)})
            VALUES ({', '.join(placeholders)})
            ON CONFLICT ({key})
            DO UPDATE SET {update_clause}
            WHERE {newer}
        """  # nosec B608  # table from ensure_*, columns checked by _safe_column, values bound

        return sql.strip(), values
