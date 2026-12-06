"""
Schema Manager - Creates and manages PostgreSQL tables from template definitions.

Responsibilities:
- Generate CREATE TABLE DDL from template field definitions
- Handle schema evolution (ALTER TABLE for new fields)
- Track migrations in _wip_schema_migrations table
"""

import contextlib
import hashlib
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any, ClassVar, cast

import asyncpg

from .models import FieldType, FileFieldConfig, ReportingConfig, SemanticType, SyncStrategy, TemplateField

logger = logging.getLogger(__name__)

# Registered views read with the privileges of whoever reads them, not of
# their owner, which owns every schema: a namespace-scoped reader sees through
# a view only what it could read directly.
REGISTERED_VIEW_OPTIONS = "security_invoker = true"


class NamespaceDeletedError(Exception):
    """The namespace was deleted, so its reporting schema must not be created.

    Raised instead of re-creating the schema of a deleted namespace. An event
    still in flight when the namespace was deleted carries data that no longer
    exists anywhere else; callers drop it.
    """

    def __init__(self, namespace: str):
        super().__init__(f"Namespace {namespace!r} was deleted; not re-creating its reporting schema")
        self.namespace = namespace


# Answers a namespace's Registry status ("active", "locked", ...) or None when
# the Registry has no such namespace. Raises when the Registry cannot answer.
NamespaceStatusLookup = Callable[[str], Awaitable[str | None]]


async def registry_namespace_status(namespace: str) -> str | None:
    """The namespace's status from the Registry, or None if it has none."""
    from wip_auth.registry_client import RegistryClientBase

    record = await RegistryClientBase().get_namespace(namespace)
    return None if record is None else cast(str | None, record.get("status"))


# Deleted namespaces, written in the same transaction that drops their schema.
# A schema is only ever created after checking this table, so an event that
# arrives after a deletion cannot bring the schema back.
_TOMBSTONES_DDL = """
CREATE TABLE IF NOT EXISTS public._wip_deleted_namespaces (
    namespace TEXT PRIMARY KEY,
    deleted_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
)
"""


# The comment close_namespace sets on a namespace's schema when its deletion
# begins. It is read from the catalog with the schema itself, so the check
# costs ensure_schema's fast path nothing, and the startup grant loop
# (pg_roles) can leave a closed schema out without reading any table.
CLOSED_SCHEMA_COMMENT = "wip:closed — namespace deletion in progress"


# Tables ensure_table_for_template has already ensured, per connection pool:
# (namespace, template_id, template_version) -> schema-qualified table name.
# Shared across SchemaManager instances on the same pool, because the worker,
# batch sync and HTTP handlers each build their own SchemaManager, and an
# eviction by one (a namespace deletion, a force rebuild) must reach the
# others. Each entry holds its pool, so a recycled id() cannot alias it.
# Beside the tables, each entry counts the evictions of each namespace: an
# ensure that saw an eviction while it ran does not cache its answer.
_ENSURED_TABLES: dict[
    int, tuple[asyncpg.Pool, dict[tuple[str, str, int], str], dict[str, int]]
] = {}


def index_name(table_name: str, suffix: str) -> str:
    """The name of a table's index: ``<table>_<suffix>``, or, when that
    passes PostgreSQL's 63-byte limit, its first 54 bytes, ``_`` and 8 hex
    characters of a hash of the whole name. PostgreSQL would cut a longer
    name, two of a long table's index names would cut to the same name, and
    ``CREATE INDEX IF NOT EXISTS`` would then skip the second index."""
    name = f"{table_name}_{suffix}"
    raw = name.encode()
    if len(raw) <= 63:
        return name
    digest = hashlib.sha1(raw, usedforsecurity=False).hexdigest()[:8]
    return f"{raw[:54].decode(errors='ignore')}_{digest}"


# Map WIP field types to PostgreSQL types
TYPE_MAPPING: dict[FieldType, str] = {
    FieldType.STRING: "TEXT",
    FieldType.NUMBER: "NUMERIC",
    # Document-store accepts any int: int8, not int4 (whose 2^31 limit made
    # a stored document fail its reporting insert).
    FieldType.INTEGER: "BIGINT",
    FieldType.BOOLEAN: "BOOLEAN",
    FieldType.DATE: "DATE",
    FieldType.DATETIME: "TIMESTAMP WITH TIME ZONE",
    FieldType.TERM: "TEXT",  # Store the value; term_id stored separately
    FieldType.REFERENCE: "TEXT",  # Store the value; the resolved id stored separately
    FieldType.FILE: "TEXT",  # Store the file_id; additional columns for metadata
    FieldType.OBJECT: "JSONB",  # Fallback if not flattened
    FieldType.ARRAY: "JSONB",  # Fallback if not flattened
}


# Map semantic types to PostgreSQL types (for simple types)
SEMANTIC_TYPE_MAPPING: dict[SemanticType, str] = {
    SemanticType.EMAIL: "TEXT",
    SemanticType.URL: "TEXT",
    SemanticType.LATITUDE: "NUMERIC(9,6)",  # Precision for 6 decimal places
    SemanticType.LONGITUDE: "NUMERIC(10,6)",  # +/- 180 needs 3 digits before decimal
    SemanticType.PERCENTAGE: "NUMERIC(6,3)",  # 0-100 with 3 decimal places
    # DURATION and GEO_POINT are complex types handled separately
}


def _selected_versions(cv: Any, ordered_versions: list[int]) -> list[int]:
    """The versions a cross_version_view selects: all, or those listed."""
    if cv.versions == "all":
        return ordered_versions
    return [v for v in ordered_versions if v in (cv.versions or [])]


def _column_mappings(cv: Any, shared: set[str]) -> dict[str, str]:
    """{target: source} for each declared column the shared columns do not
    already carry; a mapping without "from" reads its own name."""
    return {
        target: (spec or {}).get("from") or target
        for target, spec in (cv.columns or {}).items()
        if target not in shared
    }


def _mapped_column_types(
    mapped: dict[str, str], tables: list[str], col_types: dict[str, dict[str, str]],
) -> dict[str, str]:
    """The type of each mapped target column: taken from the newest table
    that has the source (or target) column. A mapping found in no table has
    no type and is left out of the view."""
    mapped_types: dict[str, str] = {}
    for target, source in mapped.items():
        for t in reversed(tables):
            dtype = col_types[t].get(target) or col_types[t].get(source)
            if dtype:
                mapped_types[target] = dtype
                break
    return mapped_types


def _cross_version_select(
    schema: str,
    table: str,
    shared_cols_sql: str,
    mapped: dict[str, str],
    mapped_types: dict[str, str],
    table_types: dict[str, str],
) -> str:
    """One version table's SELECT in the cross-version view: the shared
    columns, then each typed mapping as the table's own target column, its
    source column renamed, or a typed NULL."""
    extra = []
    for target, source in mapped.items():
        dtype = mapped_types.get(target)
        if dtype is None:
            continue
        if target in table_types:
            extra.append(f'"{target}"')
        elif source in table_types:
            extra.append(f'"{source}" AS "{target}"')
        else:
            extra.append(f'NULL::{dtype} AS "{target}"')
    cols = shared_cols_sql + (", " + ", ".join(extra) if extra else "")
    return f'SELECT {cols} FROM "{schema}"."{table}"'  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound


# The row's write counter: the document's revision (its in-place write
# count under versioned:false), else its version. Upserts compare it, so an
# in-place overwrite, which keeps the version, still lands. Named apart from
# field names a template could plausibly use.
REVISION_COLUMN = "_wip_revision"

# Views outside a schema that read relations in it (directly, through their
# rewrite rule): what DROP SCHEMA ... CASCADE takes with it elsewhere.
_FOREIGN_DEPENDENT_VIEWS_SQL = """
    SELECT DISTINCT vn.nspname AS schema, v.relname AS view
    FROM pg_depend d
    JOIN pg_rewrite r ON r.oid = d.objid
    JOIN pg_class v ON v.oid = r.ev_class
    JOIN pg_namespace vn ON vn.oid = v.relnamespace
    JOIN pg_class dc ON dc.oid = d.refobjid
    JOIN pg_namespace dn ON dn.oid = dc.relnamespace
    WHERE d.classid = 'pg_rewrite'::regclass
      AND d.refclassid = 'pg_class'::regclass
      AND dn.nspname = $1 AND vn.nspname <> $1
"""


# A row's write counter; the column may not exist yet on an old table, so
# it is read through the row's JSON, falling back to the version.
_WRITTEN = f"COALESCE((to_jsonb(t)->>'{REVISION_COLUMN}')::int, t.version)"


async def _newest_write(
    conn: asyncpg.Connection, schema: str, tables: list[str], document_id: str,
) -> int | None:
    """The highest write counter a document has in any of ``tables``."""
    newest = None
    for table in tables:
        value = await conn.fetchval(
            f'SELECT max({_WRITTEN}) FROM "{schema}"."{table}" t WHERE t.document_id = $1',  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
            document_id,
        )
        if value is not None and (newest is None or value > newest):
            newest = value
    return newest


async def _delete_document_rows(
    conn: asyncpg.Connection, schema: str, tables: list[str], document_id: str,
    up_to_revision: int | None,
) -> int:
    """Delete a document's rows from ``tables`` — only those written no
    later than ``up_to_revision`` when given. Returns the rows deleted."""
    deleted = 0
    for table in tables:
        sql = f'DELETE FROM "{schema}"."{table}" t WHERE t.document_id = $1'  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
        args: tuple[Any, ...] = (document_id,)
        if up_to_revision is not None:
            sql += f" AND {_WRITTEN} <= $2"
            args = (document_id, up_to_revision)
        result = await conn.execute(sql, *args)
        with contextlib.suppress(ValueError, IndexError):
            deleted += int(result.split()[-1])
    return deleted


class SchemaManager:
    """Manages PostgreSQL schema for reporting tables.

    Each WIP namespace maps to its own PostgreSQL schema (CASE-628). A
    namespace's reporting tables live inside its schema with natural,
    unqualified names — ``doc_<value>`` for documents and the fixed metadata
    tables (``terminologies``/``terms``/``templates``/``term_relations``) — so
    two namespaces that define the same template value get two distinct tables
    (``"clinicA".doc_patient`` vs ``"clinicB".doc_patient``) instead of
    silently sharing one. Namespace deletion is ``DROP SCHEMA CASCADE``.
    """

    def __init__(
        self,
        pool: asyncpg.Pool,
        namespace_status: NamespaceStatusLookup = registry_namespace_status,
    ):
        self.pool = pool
        self._namespace_status = namespace_status
        self._tombstones_ready = False
        # (schema, table) pairs of identity-less tables already checked for
        # the legacy unique-identity index. create_table never emits that
        # index without identity_fields, and identity_fields cannot change
        # on an existing template, so one check per table per process is
        # enough — update_table_schema runs on every synced document event.
        self._legacy_identity_index_checked: set[tuple[str, str]] = set()
        # (schema, table) pairs already holding the term_references_json index
        self._term_refs_index_checked: set[tuple[str, str]] = set()
        # terminologies tables already rid of the retired `extensible` column
        self._retired_columns_checked: set[str] = set()

    @staticmethod
    def _safe_ident(name: str) -> str:
        """Validate a value destined for a quoted SQL identifier.

        PostgreSQL identifiers are interpolated into DDL by name (they cannot
        be bound as parameters), so a namespace prefix or template value that
        contained a double-quote could break out of the quoting. Namespaces and
        template values are otherwise unconstrained (prefixes legitimately
        contain hyphens, e.g. ``customer-abc``), so we quote rather than
        restrict — but reject the one class that quoting can't contain, and
        enforce Postgres's 63-byte identifier limit so a silent truncation
        can't collide two names.
        """
        if '"' in name or "\x00" in name:
            raise ValueError(f"Unsafe SQL identifier: {name!r}")
        if len(name.encode("utf-8")) > 63:
            raise ValueError(
                f"Identifier exceeds PostgreSQL's 63-byte limit: {name!r}"
            )
        return name

    @staticmethod
    def _safe_column(name: str) -> str:
        """Validate a value destined for a quoted SQL column name.

        Column names come from template field names, and through the
        transformer from document data keys; both are otherwise
        unconstrained and are interpolated into DDL and DML inside double
        quotes. As in ``_safe_ident``, quote rather than restrict, and reject
        the one class that quoting can't contain. Long names are not
        rejected (that would stop templates that sync today): PostgreSQL
        stores them truncated to 63 bytes, so every comparison against the
        catalog goes through ``_stored_identifier``. Two names that truncate
        to the same column fail table creation loudly (duplicate column).
        """
        if '"' in name or "\x00" in name:
            raise ValueError(f"Unsafe SQL column name: {name!r}")
        return name

    def schema_for(self, namespace: str) -> str:
        """The PostgreSQL schema name for a WIP namespace (validated).

        A system schema never serves as one: deleting the namespace drops
        its schema with CASCADE, which in ``public`` would take the
        platform's own bookkeeping with it. The Registry refuses such
        prefixes; this refuses one created before it did.
        """
        if namespace in ("public", "information_schema") or namespace.startswith("pg_"):
            raise ValueError(
                f"Namespace {namespace!r} names a PostgreSQL system schema; "
                "reporting cannot use it"
            )
        return self._safe_ident(namespace)

    # Fixed-schema metadata tables every namespace schema carries.
    METADATA_TABLES: ClassVar[set[str]] = {
        "terminologies", "terms", "templates", "term_relations",
        "term_names", "term_closure",
    }

    @classmethod
    def is_reserved_relation_name(cls, name: str) -> bool:
        """Whether a relation name belongs to the platform's reporting layout.

        User-registered views must not take these names: a registered view
        named like an entity view (``doc_<value>``) would silently REPLACE
        the default query surface until the next rebuild clobbered it back —
        a quiet tug-of-war between the sync pipeline and the registration.
        Reserved: ``doc_*`` and ``_wip_*`` prefixes, per-version tables
        (``*__v<N>``), entity-core views (``*__entities``), and the fixed
        metadata tables.
        """
        lowered = name.lower()
        return (
            lowered.startswith(("doc_", "_wip_"))
            or lowered in cls.METADATA_TABLES
            or re.search(r"__v\d+$", lowered) is not None
            or lowered.endswith("__entities")
        )

    def get_table_name(
        self,
        template_value: str,
        config: ReportingConfig | None = None,
        version: int | None = None,
    ) -> str:
        """Get the bare (unqualified) relation name for a template.

        The base is ``doc_<value>`` (or the template's optional
        ``ReportingConfig.table_name`` cosmetic override) *within* the
        namespace schema — namespace isolation comes from the schema, not
        the name.

        With ``version``, this is the **physical per-version table**
        ``<base>__v<N>`` — one table per (template, version), each shaped by
        that version's own fields, so a NULL in a row means "submitted
        empty", never "not in this row's schema version". Without
        ``version`` it is the base name, which post-split is the entity
        **view** (identity-core, or the opt-in cross-version view), not a
        table. Template-store rejects values/overrides matching
        ``.*__v[0-9]+$`` so the suffix cannot collide with a real name.
        """
        base = (
            self._safe_ident(config.table_name)
            if config and config.table_name
            else self._safe_ident(f"doc_{template_value.lower()}")
        )
        if version is None:
            return base
        # Checked again with the suffix: PostgreSQL would truncate a longer
        # name, and the truncated forms of two versions can be the same table.
        return self._safe_ident(f"{base}__v{int(version)}")

    def entities_view_name(
        self, template_value: str, config: ReportingConfig | None = None
    ) -> str:
        """The always-present identity-core view: ``<base>__entities``, as
        PostgreSQL stores it (see ``entities_view_for_base``)."""
        return self.entities_view_for_base(self.get_table_name(template_value, config))

    @classmethod
    def entities_view_for_base(cls, base: str) -> str:
        """The name of a base's identity-core view as PostgreSQL stores it.

        ``<base>__entities`` passes 63 bytes once the base passes 53 (a
        template value of 50-55 bytes, or a table_name override of 54-59).
        PostgreSQL then truncates the name it creates the view under, so the
        view is created, found and reported under that truncated name.
        Template-store refuses a longer base, which leaves no room for the
        version tables' ``__v<N>``; a base over 63 bytes is also refused here,
        by ``get_table_name``."""
        return cls._stored_identifier(f"{base}__entities")

    def qualified_name(
        self,
        namespace: str,
        template_value: str,
        config: ReportingConfig | None = None,
        version: int | None = None,
    ) -> str:
        """Schema-qualified, quote-safe relation reference for use in SQL.

        e.g. ``"clinicA"."doc_patient__v3"`` (with ``version``) or the
        entity view ``"clinicA"."doc_patient"`` (without). Callers building
        SQL by hand should use this rather than constructing the name.
        """
        schema = self.schema_for(namespace)
        table = self.get_table_name(template_value, config, version)
        return f'"{schema}"."{table}"'

    def _generate_column_ddl(self, field: TemplateField) -> list[tuple[str, str]]:
        """
        Generate column definitions for a field.

        Returns list of (column_name, column_type) tuples.
        For term fields, generates both value and term_id columns.
        For file fields, generates file_id, filename, and content_type columns (or JSONB for multiple).
        For semantic types, generates appropriate columns with optimized PostgreSQL types.
        Objects and arrays are one JSONB column each; nothing is flattened
        into further columns or rows (the whole document is also in data_json).
        """
        columns = []
        # Every column, index and full-text name for this field derives from
        # its name, so validating it here covers all of them.
        col_name = self._safe_column(field.name)

        # Check for semantic types first - they may override base type handling
        if field.semantic_type:
            columns.extend(self._generate_semantic_columns(col_name, field.semantic_type))
            return columns

        if field.type == FieldType.TERM:
            # Term fields get two columns: value and term_id
            columns.append((col_name, "TEXT"))
            columns.append((f"{col_name}_term_id", "TEXT"))

        elif field.type == FieldType.FILE:
            # File fields: check if multiple files allowed
            is_multiple = field.file_config and field.file_config.multiple
            if is_multiple:
                # Multiple files stored as JSONB array
                columns.append((col_name, "JSONB"))
            else:
                # Single file gets three columns: file_id, filename, content_type
                columns.append((f"{col_name}_file_id", "TEXT"))
                columns.append((f"{col_name}_filename", "TEXT"))
                columns.append((f"{col_name}_content_type", "TEXT"))

        elif field.type == FieldType.REFERENCE:
            # Reference fields get two columns: the value as submitted, and
            # the canonical id it resolved to (the column a join uses)
            columns.append((col_name, "TEXT"))
            columns.append((f"{col_name}_ref_id", "TEXT"))

        elif field.type == FieldType.OBJECT:
            # Objects are stored as JSONB (flattening handled by transformer)
            columns.append((col_name, "JSONB"))

        elif field.type == FieldType.ARRAY:
            # Arrays stored as JSONB if not flattened
            # Flattening creates multiple rows, handled by transformer
            columns.append((col_name, "JSONB"))

        else:
            # Simple types
            pg_type = TYPE_MAPPING.get(field.type, "TEXT")
            columns.append((col_name, pg_type))

        return columns

    def _generate_semantic_columns(
        self,
        col_name: str,
        semantic_type: SemanticType,
    ) -> list[tuple[str, str]]:
        """
        Generate columns for semantic types.

        Some semantic types need additional columns for optimized queries:
        - duration: JSONB + normalized seconds + unit term_id
        - geo_point: JSONB + separate lat/lon columns
        - Others: Just use the semantic type mapping
        """
        columns = []

        if semantic_type == SemanticType.DURATION:
            # Duration needs 3 columns for optimal querying
            columns.append((col_name, "JSONB"))  # Original {value, unit} object
            columns.append((f"{col_name}_seconds", "NUMERIC"))  # Normalized to seconds
            columns.append((f"{col_name}_unit_term_id", "TEXT"))  # Reference to time unit term

        elif semantic_type == SemanticType.GEO_POINT:
            # Geo point needs 3 columns for spatial queries
            columns.append((col_name, "JSONB"))  # Original {latitude, longitude} object
            columns.append((f"{col_name}_latitude", "NUMERIC(9,6)"))  # For spatial queries
            columns.append((f"{col_name}_longitude", "NUMERIC(10,6)"))  # For spatial queries

        else:
            # Simple semantic types use the mapped PostgreSQL type
            pg_type = SEMANTIC_TYPE_MAPPING.get(semantic_type, "TEXT")
            columns.append((col_name, pg_type))

        return columns

    # Every column a document table carries besides its fields: a field of
    # one of these names gets a data_ prefix. One list for the DDL, the
    # parity oracle and the transformer (system_columns()).
    SYSTEM_COLUMNS: ClassVar[frozenset[str]] = frozenset({
        "document_id", "namespace", "template_id", "template_version", "version",
        REVISION_COLUMN, "status", "identity_hash", "created_at", "created_by",
        "updated_at", "updated_by", "data_json", "term_references_json",
        "file_references_json", "references_json",
    })
    # Relationship templates also carry their endpoints' ids.
    RELATIONSHIP_COLUMNS: ClassVar[frozenset[str]] = frozenset({"source_ref_id", "target_ref_id"})

    @classmethod
    def system_columns(cls, usage: str = "entity") -> frozenset[str]:
        """The system columns of a table of this template usage."""
        if usage == "relationship":
            return cls.SYSTEM_COLUMNS | cls.RELATIONSHIP_COLUMNS
        return cls.SYSTEM_COLUMNS

    @staticmethod
    def _full_text_columns(base_col: str) -> list[tuple[str, str]]:
        """Return the (search, tsv) column pair for a full-text-indexed field.

        Two-column shape:
          - <field>_search TEXT — written by the transformer with markdown
            stripped via reporting_sync.transformer._strip_md so query-time
            tokenisation operates on plain prose, not link/code-fence syntax.
          - <field>_tsv tsvector GENERATED ALWAYS AS (...) STORED — the
            query target. Computed automatically from <field>_search;
            never written directly. setweight('B') is the v1 default
            weight (matches the fireside design — uniform 'B' for now;
            per-field weighting comes when a real consumer asks).

        The GENERATED column means we never need to compute tsvector in
        the transformer — Postgres recomputes on every write to the
        _search column. GIN index on _tsv is added separately by the
        DDL generator.
        """
        return [
            (f"{base_col}_search", "TEXT"),
            (
                f"{base_col}_tsv",
                "tsvector GENERATED ALWAYS AS ("
                f'setweight(to_tsvector(\'english\', coalesce("{base_col}_search", \'\')), \'B\')'
                ") STORED",
            ),
        ]

    def generate_create_table_ddl(
        self,
        namespace: str,
        template_value: str,
        template_version: int,
        fields: list[TemplateField],
        config: ReportingConfig | None = None,
        usage: str = "entity",
        identity_fields: list[str] | None = None,
    ) -> str:
        """Generate CREATE TABLE statement for a template.

        For templates with usage='relationship', adds source_ref_id and
        target_ref_id columns + indexes so SQL JOINs against the endpoint
        document tables work cleanly. The columns hold the canonical
        document_id of each endpoint, filled by the transformer from the
        event's enrichment (data.source_ref_resolved) or, on a batch read,
        the document's references array.

        identity_fields: the template's declared identity_fields list. An
        empty list (or None) is the platform's first-class append-only
        declaration per PoNIF #3 — every doc gets identity_hash="" and
        the partial-unique index on (namespace, identity_hash) WHERE
        status='active' would collide on every doc beyond the first.
        Skip the index in that case; document_id remains the upsert key
        via the worker's ON CONFLICT (document_id), so version-bumps of
        the same doc still work.
        """
        table_name = self.get_table_name(template_value, config, template_version)
        qualified = self.qualified_name(namespace, template_value, config, template_version)
        include_metadata = config.include_metadata if config else True
        strategy = config.sync_strategy if config else SyncStrategy.LATEST_ONLY

        columns = []

        # System columns (always present)
        # For all_versions strategy, PK is composite (document_id, version)
        # so document_id column does not carry PRIMARY KEY inline
        if strategy == SyncStrategy.ALL_VERSIONS:
            columns.extend([
                ("document_id", "TEXT NOT NULL"),
                ("namespace", "VARCHAR(255) NOT NULL DEFAULT 'wip'"),
                ("template_id", "TEXT NOT NULL"),
                ("template_version", "INTEGER NOT NULL"),
                ("version", "INTEGER NOT NULL"),
                (REVISION_COLUMN, "INTEGER"),
                ("status", "VARCHAR(20) NOT NULL"),
                ("identity_hash", "TEXT NOT NULL"),
            ])
        else:
            columns.extend([
                ("document_id", "TEXT PRIMARY KEY"),
                ("namespace", "VARCHAR(255) NOT NULL DEFAULT 'wip'"),
                ("template_id", "TEXT NOT NULL"),
                ("template_version", "INTEGER NOT NULL"),
                ("version", "INTEGER NOT NULL"),
                (REVISION_COLUMN, "INTEGER"),
                ("status", "VARCHAR(20) NOT NULL"),
                ("identity_hash", "TEXT NOT NULL"),
            ])

        if include_metadata:
            columns.extend([
                ("created_at", "TIMESTAMP WITH TIME ZONE NOT NULL"),
                ("created_by", "TEXT"),
                ("updated_at", "TIMESTAMP WITH TIME ZONE"),
                ("updated_by", "TEXT"),
            ])

        # Data columns from template fields
        # Prefix with "data_" if field name conflicts with system columns
        full_text_base_cols: list[str] = []
        system = self.system_columns(usage)
        for field in fields:
            field_columns = self._generate_column_ddl(field)
            # Check if the base field name conflicts
            needs_prefix = field.name in system
            for col_name, col_type in field_columns:
                if needs_prefix:
                    # Prefix all columns for this field (base and term_id)
                    col_name = f"data_{col_name}"
                columns.append((col_name, col_type))

            # Full-text-indexed string fields get the (search, tsv) pair.
            # Validator at template-creation enforces type=string, so the
            # check here is defensive — silently skip non-string fields
            # rather than emit broken DDL.
            if getattr(field, "full_text_indexed", None) and field.type == FieldType.STRING:
                base_col = f"data_{field.name}" if needs_prefix else field.name
                columns.extend(self._full_text_columns(base_col))
                full_text_base_cols.append(base_col)

        # JSON columns for full data (useful for complex queries)
        columns.extend([
            ("data_json", "JSONB"),
            ("term_references_json", "JSONB"),
            ("file_references_json", "JSONB"),
            ("references_json", "JSONB"),
        ])

        # Phase 7 — relationship templates get explicit canonical-id columns
        # for the two endpoints. JOIN like:
        #   doc_experiment_input rel
        #     JOIN doc_experiment e ON e.document_id = rel.source_ref_id
        if usage == "relationship":
            columns.extend([
                ("source_ref_id", "TEXT"),
                ("target_ref_id", "TEXT"),
            ])

        # Build the DDL
        column_defs = ",\n    ".join(f'"{name}" {col_type}' for name, col_type in columns)

        # For all_versions strategy, add composite primary key constraint
        if strategy == SyncStrategy.ALL_VERSIONS:
            column_defs += ",\n    PRIMARY KEY (document_id, version)"

        # Table references are schema-qualified ({qualified}, e.g.
        # "clinicA"."doc_patient"); index NAMES stay bare (index_name: "<table>_...")
        # — Postgres places an index in its table's schema automatically, and
        # two namespace schemas may each hold an index of the same name.
        ddl = f"""
CREATE TABLE IF NOT EXISTS {qualified} (
    {column_defs}
);

-- Indexes
CREATE INDEX IF NOT EXISTS "{index_name(table_name, 'namespace_idx')}" ON {qualified}(namespace);
CREATE INDEX IF NOT EXISTS "{index_name(table_name, 'ns_template_id_idx')}" ON {qualified}(namespace, template_id);
CREATE INDEX IF NOT EXISTS "{index_name(table_name, 'ns_status_idx')}" ON {qualified}(namespace, status);
CREATE INDEX IF NOT EXISTS "{index_name(table_name, 'ns_identity_hash_idx')}" ON {qualified}(namespace, identity_hash);
-- Containment lookups of the documents holding a term (referenced-by, term documents)
CREATE INDEX IF NOT EXISTS "{index_name(table_name, 'term_refs_idx')}" ON {qualified} USING GIN (term_references_json jsonb_path_ops);
-- Containment lookups of the documents holding a reference (any type, any depth)
CREATE INDEX IF NOT EXISTS "{index_name(table_name, 'refs_idx')}" ON {qualified} USING GIN (references_json jsonb_path_ops);
"""
        # Joins on a reference field's resolved id
        for ref_col in self._ref_id_columns(fields, system):
            ddl += (
                f'CREATE INDEX IF NOT EXISTS "{index_name(table_name, f"{ref_col}_idx")}" '
                f'ON {qualified}("{ref_col}");\n'
            )

        # The created_at index only exists when metadata columns do — otherwise
        # it references a column that was excluded (include_metadata=False).
        if include_metadata:
            ddl += (
                f'CREATE INDEX IF NOT EXISTS "{index_name(table_name, "ns_created_at_idx")}" '
                f"ON {qualified}(namespace, created_at);\n"
            )

        # Partial unique index only applies to latest_only strategy
        # (all_versions tables store multiple versions per document_id).
        # Skip it for identity-less templates: identity_hash is "" for
        # every doc, so the partial-unique constraint on
        # (namespace, identity_hash) WHERE status='active' would admit
        # exactly one active doc per namespace and reject the rest with
        # UniqueViolationError. Empty identity_fields = append-only mode.
        if strategy != SyncStrategy.ALL_VERSIONS and identity_fields:
            ddl += f"""
-- Partial unique index for active documents by identity within namespace
CREATE UNIQUE INDEX IF NOT EXISTS "{index_name(table_name, 'ns_active_identity_idx')}"
ON {qualified}(namespace, identity_hash) WHERE status = 'active';
"""

        if usage == "relationship":
            ddl += f"""
-- Relationship endpoint indexes (Phase 7) for SQL JOINs against doc_<endpoint>
CREATE INDEX IF NOT EXISTS "{index_name(table_name, 'source_ref_id_idx')}" ON {qualified}(source_ref_id);
CREATE INDEX IF NOT EXISTS "{index_name(table_name, 'target_ref_id_idx')}" ON {qualified}(target_ref_id);
"""

        # Full-text-search GIN indexes — one per indexed field. The
        # _tsv column is GENERATED ALWAYS, so the index stays current
        # automatically as documents are written.
        for base_col in full_text_base_cols:
            ddl += (
                f'\nCREATE INDEX IF NOT EXISTS "{index_name(table_name, f"{base_col}_tsv_idx")}" '
                f'ON {qualified} USING GIN ("{base_col}_tsv");\n'
            )

        return ddl.strip()

    @staticmethod
    def parse_template_fields(fields_data: list[dict]) -> list[TemplateField]:
        """Parse raw template field dicts (as the template-store API returns
        them) into TemplateField models. The single conversion point shared by
        table creation and the parity check — both must see identical fields
        or the parity oracle drifts from what sync actually builds. A field's
        name comes back as its column base: dots replaced by underscores."""
        fields: list[TemplateField] = []
        for f in fields_data:
            file_config = None
            if f.get("file_config"):
                file_config = FileFieldConfig(**f["file_config"])
            array_file_config = None
            if f.get("array_file_config"):
                array_file_config = FileFieldConfig(**f["array_file_config"])
            semantic_type = None
            if f.get("semantic_type"):
                semantic_type = SemanticType(f["semantic_type"])

            fields.append(TemplateField(
                # Dots become underscores, as the transformer names its row
                # keys: a column made from the dotted name (a template stored
                # before template-store refused dots) matched no row, and
                # every document of it failed to sync. An existing table gains
                # the underscored column on its next ensure.
                name=f["name"].replace(".", "_"),
                label=f.get("label"),
                type=FieldType(f["type"]),
                mandatory=f.get("mandatory", False),
                terminology_ref=f.get("terminology_ref"),
                template_ref=f.get("template_ref"),
                array_item_type=FieldType(f["array_item_type"]) if f.get("array_item_type") else None,
                array_terminology_ref=f.get("array_terminology_ref"),
                array_template_ref=f.get("array_template_ref"),
                file_config=file_config,
                array_file_config=array_file_config,
                semantic_type=semantic_type,
                full_text_indexed=f.get("full_text_indexed"),
            ))
        return fields

    def _ref_id_columns(self, fields: list[TemplateField], system: frozenset[str]) -> list[str]:
        """The <field>_ref_id columns of these fields, named as the DDL names
        them: one per top-level reference field."""
        return [
            f"data_{col}" if field.name in system else col
            for field in fields
            if field.type == FieldType.REFERENCE
            for col, _col_type in self._generate_column_ddl(field)
            if col == f"{self._safe_column(field.name)}_ref_id"
        ]

    async def _add_reference_columns(
        self, conn: asyncpg.Connection, table_name: str, qualified: str,
        fields: list[TemplateField], usage: str, existing_columns: set[str],
    ) -> list[str]:
        """Tables created before references reached reporting get the
        references_json column and its GIN index, and an index on each
        <field>_ref_id column the field loop has just added. Only what was
        missing is executed and recorded."""
        statements: list[str] = []
        if "references_json" not in existing_columns:
            statements += [
                f'ALTER TABLE {qualified} ADD COLUMN IF NOT EXISTS "references_json" JSONB',
                f'CREATE INDEX IF NOT EXISTS "{index_name(table_name, "refs_idx")}" '
                f"ON {qualified} USING GIN (references_json jsonb_path_ops)",
            ]
        for ref_col in self._ref_id_columns(fields, self.system_columns(usage)):
            if self._stored_identifier(ref_col) not in existing_columns:
                statements.append(
                    f'CREATE INDEX IF NOT EXISTS "{index_name(table_name, f"{ref_col}_idx")}" '
                    f'ON {qualified}("{ref_col}")'
                )
        for sql in statements:
            await conn.execute(sql)
        return statements

    def expected_columns_for_template(
        self,
        fields: list[TemplateField],
        config: ReportingConfig | None = None,
        usage: str = "entity",
    ) -> set[str]:
        """Column names the sync pipeline would create for these fields.

        Derived from the same _generate_column_ddl / SYSTEM_COLUMNS-prefix /
        full-text rules create_table and update_table_schema apply, so a
        parity check comparing against information_schema measures exactly
        what sync builds. Covers field-derived columns only — the fixed
        system columns are created with the table and cannot drift
        independently.
        """
        expected: set[str] = set()
        system = self.system_columns(usage)
        for field in fields:
            needs_prefix = field.name in system
            for col_name, _col_type in self._generate_column_ddl(field):
                expected.add(f"data_{col_name}" if needs_prefix else col_name)
            if field.full_text_indexed and field.type == FieldType.STRING:
                base_col = f"data_{field.name}" if needs_prefix else field.name
                for fts_col, _fts_type in self._full_text_columns(base_col):
                    expected.add(fts_col)
        if usage == "relationship":
            expected.update(("source_ref_id", "target_ref_id"))
        # As the catalog stores them: long names are truncated to 63 bytes.
        return {self._stored_identifier(c) for c in expected}

    async def ensure_schema(self, namespace: str) -> str:
        """Create the namespace's PostgreSQL schema if absent. Returns its name.

        Concurrency-safe on purpose: ``CREATE SCHEMA IF NOT EXISTS`` is NOT —
        two concurrent callers can both pass the exists-check and the loser
        dies on the catalog's unique index (pg_namespace_nspname_index). A
        restore fans out per-template batch syncs that all ensure the same
        namespace schema at once; losing that race must mean "someone else
        just created it", never a failed sync (it halted a live kb restore
        at the structure gate: three templates lost, three tables missing).

        A deleted namespace's schema is never re-created. Events, retries and
        replays can still arrive after a namespace deletion dropped the schema;
        creating it again would leave an orphan schema holding only that late
        row. A missing schema is created only when no tombstone names the
        namespace, or the Registry says the namespace is active again (it was
        re-created under the same prefix). Otherwise NamespaceDeletedError is
        raised. The tombstone check runs under the same advisory lock as
        drop_namespace_schema, so a create cannot slip in behind a drop.
        """
        schema = self.schema_for(namespace)
        async with self.pool.acquire() as conn:
            # Fast path: an existing schema costs one catalog read, as the
            # plain CREATE SCHEMA IF NOT EXISTS did. If a drop lands right
            # after this, the caller's next statement fails on the missing
            # schema and the retry comes back through the guarded path. A
            # schema whose namespace is closed (its deletion has begun, see
            # close_namespace) is not handed out: nothing may write into it.
            row = await conn.fetchrow(
                "SELECT obj_description(oid, 'pg_namespace') AS note FROM pg_namespace WHERE nspname = $1",
                schema,
            )
            if row is not None:
                if row["note"] == CLOSED_SCHEMA_COMMENT:
                    raise NamespaceDeletedError(namespace)
                return schema

            await self._ensure_tombstone_table(conn)
            async with conn.transaction():
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))", f"wip-ns:{schema}"
                )
                if await conn.fetchval("SELECT 1 FROM pg_namespace WHERE nspname = $1", schema):
                    return schema
                tombstoned = await conn.fetchval(
                    "SELECT 1 FROM public._wip_deleted_namespaces WHERE namespace = $1",
                    namespace,
                )
                if tombstoned:
                    # Deletion keeps the namespace 'locked' until its record is
                    # removed, so only 'active' means it exists again. An
                    # unreachable Registry raises: never create on doubt.
                    if await self._namespace_status(namespace) != "active":
                        raise NamespaceDeletedError(namespace)
                    await conn.execute(
                        "DELETE FROM public._wip_deleted_namespaces WHERE namespace = $1",
                        namespace,
                    )
                    logger.info(f"Namespace {namespace!r} was re-created; clearing its tombstone")
                # A caller outside this guard can still create it concurrently
                # — the desired state holds either way.
                with contextlib.suppress(asyncpg.UniqueViolationError):
                    async with conn.transaction():
                        await conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
        return schema

    async def _ensure_tombstone_table(self, conn: asyncpg.Connection) -> None:
        """Create the tombstone table once per process.

        Concurrent first creators can collide on the catalog even with IF NOT
        EXISTS; the loser's table exists all the same. The collision surfaces
        as a unique violation, a duplicate table, or — when the winner commits
        between the loser's relation check and its row-type check — a
        duplicate object ("type ... already exists"). The savepoint keeps a
        surrounding transaction usable after that collision.
        """
        if self._tombstones_ready:
            return
        with contextlib.suppress(
            asyncpg.UniqueViolationError, asyncpg.DuplicateTableError, asyncpg.DuplicateObjectError,
        ):
            async with conn.transaction():
                await conn.execute(_TOMBSTONES_DDL)
        self._tombstones_ready = True

    async def close_namespace(self, namespace: str) -> bool:
        """Close a namespace whose deletion has begun: no role but the owner
        may read its schema any more, and no new sync reaches it.

        Records the tombstone that drop_namespace_schema writes, now, under
        the same advisory lock, and marks the schema closed
        (CLOSED_SCHEMA_COMMENT), so ensure_schema refuses it from here on and
        the startup grant loop leaves it out, and drops the namespace's
        entries from the ensured-table cache, so a document event's next
        ensure goes through ensure_schema and is refused too. An ensure
        already running does not put its entry back. A write already past
        its ensure when this commits can still land; the deletion's drop
        step removes it with the schema. Then revokes USAGE on
        the schema from every role holding it directly: the reader the
        privileged SQL runs as, and the per-namespace roles scoped reads
        inherit. Without USAGE nothing in the schema can be read — not by a
        query naming it, nor by a function reading whatever its argument
        names — which no check on SQL text could promise.

        Idempotent. Returns whether the schema existed.
        """
        schema = self.schema_for(namespace)
        async with self.pool.acquire() as conn, conn.transaction():
            await self._ensure_tombstone_table(conn)
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1))", f"wip-ns:{schema}"
            )
            await conn.execute(
                """
                INSERT INTO public._wip_deleted_namespaces (namespace) VALUES ($1)
                ON CONFLICT (namespace) DO NOTHING
                """,
                namespace,
            )
            grantees = await conn.fetch(
                """
                SELECT CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE a.grantee::regrole::text END AS role
                FROM pg_namespace n, aclexplode(n.nspacl) a
                WHERE n.nspname = $1 AND a.privilege_type = 'USAGE' AND a.grantee <> n.nspowner
                """,
                schema,
            )
            if not await conn.fetchval("SELECT 1 FROM pg_namespace WHERE nspname = $1", schema):
                return False
            await conn.execute(f"COMMENT ON SCHEMA \"{schema}\" IS '{CLOSED_SCHEMA_COMMENT}'")
            for row in grantees:
                # regrole::text quotes a name that needs it; PUBLIC is a keyword.
                await conn.execute(f'REVOKE USAGE ON SCHEMA "{schema}" FROM {row["role"]}')
        self._forget_ensured(namespace)
        logger.info(f"Namespace {namespace!r} closed: {len(grantees)} role(s) lost USAGE on its schema")
        return True

    async def open_namespace_schemas(self) -> list[str]:
        """The namespace schemas this pool's role owns that are not closed."""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT nspname FROM pg_namespace
                WHERE nspowner = (SELECT oid FROM pg_roles WHERE rolname = current_user)
                  AND nspname NOT IN ('public', 'information_schema') AND nspname NOT LIKE 'pg\\_%'
                  AND obj_description(oid, 'pg_namespace') IS DISTINCT FROM $1
                ORDER BY nspname
                """,
                CLOSED_SCHEMA_COMMENT,
            )
        return [r["nspname"] for r in rows]

    async def drop_namespace_schema(self, namespace: str) -> int:
        """Drop the namespace's schema and return how many rows went with it.

        The row count exists for the caller's audit trail: Registry's
        namespace-deletion journal records `postgres_rows` as an integer, and
        DROP SCHEMA alone has no count to offer — a bare "dropped" answer
        forces the caller to invent one (a None here once propagated into the
        int-typed journal and made every namespace DELETE return a validation
        error while the deletion itself succeeded). Counting first is cheap at
        namespace-deletion frequency. Returns 0 when the schema doesn't exist.

        Records a tombstone for the namespace in the same transaction, under
        the advisory lock ensure_schema takes, even when no schema exists: a
        late event must not create one afterwards.
        """
        schema = self.schema_for(namespace)
        total = 0
        async with self.pool.acquire() as conn, conn.transaction():
            await self._ensure_tombstone_table(conn)
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1))", f"wip-ns:{schema}"
            )
            await conn.execute(
                """
                INSERT INTO public._wip_deleted_namespaces (namespace) VALUES ($1)
                ON CONFLICT (namespace) DO UPDATE SET deleted_at = NOW()
                """,
                namespace,
            )
            tables = await conn.fetch(
                """
                SELECT table_name FROM information_schema.tables
                WHERE table_schema = $1 AND table_type = 'BASE TABLE'
                """,
                schema,
            )
            for row in tables:
                table = self._safe_ident(row["table_name"])
                count = await conn.fetchval(
                    f'SELECT COUNT(*) FROM "{schema}"."{table}"'  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
                )
                total += int(count or 0)
            # CASCADE also drops views in OTHER namespaces that read this
            # schema. Their registrations go with them: a registration whose
            # view is gone, and cannot be recreated, would read as registered.
            foreign = await conn.fetch(_FOREIGN_DEPENDENT_VIEWS_SQL, schema)
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            for view in foreign:
                status = await conn.execute(
                    "DELETE FROM public._wip_views WHERE namespace = $1 AND view_name = $2",
                    view["schema"], view["view"],
                )
                if status != "DELETE 0":
                    logger.warning(
                        f'Registered view "{view["schema"]}"."{view["view"]}" read '
                        f"namespace {namespace!r} and was dropped with it"
                    )
        self._forget_ensured(namespace)
        return total

    async def table_exists(self, schema: str, table_name: str) -> bool:
        """Check if a table exists in the given namespace schema."""
        async with self.pool.acquire() as conn:
            return cast(bool, await conn.fetchval(
                """
                SELECT EXISTS (
                    SELECT FROM information_schema.tables
                    WHERE table_schema = $1
                    AND table_name = $2
                    AND table_type = 'BASE TABLE'
                )
                """,
                schema,
                table_name,
            ))

    async def get_existing_columns(self, schema: str, table_name: str) -> set[str]:
        """Get set of existing column names for a table in a namespace schema."""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = $1 AND table_name = $2
                """,
                schema,
                table_name,
            )
            return {row["column_name"] for row in rows}

    @staticmethod
    async def _gin_indexed_columns(
        conn: asyncpg.Connection, schema: str, table_name: str
    ) -> set[str]:
        """The columns of a table that a GIN index covers, as PostgreSQL
        stores their names. Asked by column, not by index name: an index
        created under an older or truncated name is found too."""
        rows = await conn.fetch(
            """
            SELECT DISTINCT a.attname
            FROM pg_index i
            JOIN pg_class t ON t.oid = i.indrelid
            JOIN pg_namespace n ON n.oid = t.relnamespace
            JOIN pg_class ic ON ic.oid = i.indexrelid
            JOIN pg_am am ON am.oid = ic.relam
            JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = ANY(i.indkey)
            WHERE n.nspname = $1 AND t.relname = $2 AND am.amname = 'gin'
            """,
            schema,
            table_name,
        )
        return {row["attname"] for row in rows}

    @staticmethod
    def _stored_identifier(name: str) -> str:
        """The name PostgreSQL actually stores for an identifier: it truncates
        identifiers to 63 bytes (NAMEDATALEN - 1). Comparing an untruncated
        long name against pg_indexes would never match and re-create forever."""
        raw = name.encode()
        return raw[:63].decode(errors="ignore") if len(raw) > 63 else name

    async def create_table(
        self,
        namespace: str,
        template_value: str,
        template_version: int,
        fields: list[TemplateField],
        config: ReportingConfig | None = None,
        usage: str = "entity",
        identity_fields: list[str] | None = None,
    ) -> str:
        """Create a table for a template in the namespace's schema."""
        schema = await self.ensure_schema(namespace)
        ddl = self.generate_create_table_ddl(
            namespace, template_value, template_version, fields, config,
            usage=usage, identity_fields=identity_fields,
        )
        table_name = self.get_table_name(template_value, config, template_version)

        logger.info(f'Creating table "{schema}"."{table_name}" for template {template_value}')

        async with self.pool.acquire() as conn:
            await conn.execute(ddl)
            # The DDL carries the term_references_json index: no catch-up needed.
            self._term_refs_index_checked.add((schema, table_name))

            # Record the migration. Keyed on (namespace, template_value,
            # version): template_value is unique only per namespace, so the key
            # must include the namespace or two namespaces' migrations collide.
            await conn.execute(
                """
                INSERT INTO public._wip_schema_migrations
                    (namespace, template_value, template_version, migration_sql)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (namespace, template_value, template_version) DO NOTHING
                """,
                namespace,
                template_value,
                template_version,
                ddl,
            )

        logger.info(f'Table "{schema}"."{table_name}" created successfully')
        return ddl

    async def update_table_schema(
        self,
        namespace: str,
        template_value: str,
        template_version: int,
        fields: list[TemplateField],
        config: ReportingConfig | None = None,
        usage: str = "entity",
        identity_fields: list[str] | None = None,
        *,
        table_known_to_exist: bool = False,
    ) -> list[str]:
        """
        Update table schema if template has new fields.

        Only adds new columns; never removes or modifies existing columns
        to preserve historical data.

        For identity-less templates whose table was created under a
        previous schema-manager version (when the unique-identity index
        was always emitted), drop the now-broken index so identity-less
        sync can land docs.

        A caller that has just confirmed the table exists passes
        table_known_to_exist=True to skip a second catalog lookup; without
        it, a missing table is created.
        """
        schema = self.schema_for(namespace)
        table_name = self.get_table_name(template_value, config, template_version)
        qualified = self.qualified_name(namespace, template_value, config, template_version)

        if not table_known_to_exist and not await self.table_exists(schema, table_name):
            await self.create_table(
                namespace, template_value, template_version, fields, config,
                usage=usage, identity_fields=identity_fields,
            )
            return [f"Created table {table_name}"]

        existing_columns = await self.get_existing_columns(schema, table_name)
        migrations = []
        has_fts = any(
            getattr(f, "full_text_indexed", None) and f.type == FieldType.STRING
            for f in fields
        )

        async with self.pool.acquire() as conn:
            # Read once, only when an FTS index may need ensuring: this path
            # runs on every synced document event.
            gin_columns = (
                await self._gin_indexed_columns(conn, schema, table_name) if has_fts else set()
            )
            # Identity-less template + legacy unique-identity index?
            # Drop it. The index was created when this schema-manager
            # always emitted it; identity_hash="" makes it collide on
            # every doc beyond the first.
            if (
                not identity_fields
                and (schema, table_name) not in self._legacy_identity_index_checked
            ):
                # Compared as stored: PostgreSQL truncates a long index name.
                idx_name = self._stored_identifier(f"{table_name}_ns_active_identity_idx")
                idx_exists = await conn.fetchval(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM pg_indexes
                        WHERE schemaname = $1
                          AND tablename = $2
                          AND indexname = $3
                    )
                    """,
                    schema,
                    table_name,
                    idx_name,
                )
                if idx_exists:
                    drop_sql = f'DROP INDEX IF EXISTS "{schema}"."{idx_name}"'
                    await conn.execute(drop_sql)
                    migrations.append(drop_sql)
                    logger.info(
                        f"Dropped legacy unique-identity index {idx_name} "
                        f"(template {template_value} has no identity_fields)"
                    )
                self._legacy_identity_index_checked.add((schema, table_name))
            migrations += await self._add_revision_column(conn, qualified, existing_columns)
            migrations += await self._ensure_term_refs_index(
                conn, schema, table_name, qualified, existing_columns,
            )
            # Phase 7 — relationship templates need source_ref_id / target_ref_id
            # columns + indexes. Add them lazily when missing so legacy
            # relationship templates that pre-date Phase 7 catch up on next
            # event. Index creation is idempotent.
            if usage == "relationship":
                for col in ("source_ref_id", "target_ref_id"):
                    if col not in existing_columns:
                        alter_sql = f'ALTER TABLE {qualified} ADD COLUMN IF NOT EXISTS "{col}" TEXT'
                        await conn.execute(alter_sql)
                        migrations.append(alter_sql)
                        idx_sql = (
                            f'CREATE INDEX IF NOT EXISTS '
                            f'"{index_name(table_name, f"{col}_idx")}" ON {qualified}({col})'
                        )
                        await conn.execute(idx_sql)
                        migrations.append(idx_sql)

            for field in fields:
                field_columns = self._generate_column_ddl(field)
                # Check if the base field name conflicts
                needs_prefix = field.name in self.system_columns(usage)
                for col_name, col_type in field_columns:
                    if needs_prefix:
                        # Prefix all columns for this field (base and term_id)
                        col_name = f"data_{col_name}"
                    if self._stored_identifier(col_name) not in existing_columns:
                        # Remove PRIMARY KEY, NOT NULL constraints for ALTER TABLE ADD COLUMN
                        clean_type = col_type.replace(" PRIMARY KEY", "").replace(" NOT NULL", "")
                        # IF NOT EXISTS: a concurrent ensure of the same table
                        # may add it between the catalog read and this ALTER.
                        alter_sql = (
                            f'ALTER TABLE {qualified} ADD COLUMN IF NOT EXISTS "{col_name}" {clean_type}'
                        )

                        logger.info(f"Adding column {col_name} to {table_name}")
                        await conn.execute(alter_sql)
                        migrations.append(alter_sql)

                # Full-text-indexed string fields: ensure the (search,
                # tsv) column pair and the GIN index exist, so legacy tables
                # created before FTS landed catch up here. Only what is
                # actually missing is executed and recorded: a no-op
                # CREATE INDEX IF NOT EXISTS still takes a SHARE lock on the
                # table, and recording it would append to the migration row
                # on every document event.
                if (
                    getattr(field, "full_text_indexed", None)
                    and field.type == FieldType.STRING
                ):
                    base_col = f"data_{field.name}" if needs_prefix else field.name
                    for fts_col, fts_type in self._full_text_columns(base_col):
                        if self._stored_identifier(fts_col) not in existing_columns:
                            alter_sql = (
                                f'ALTER TABLE {qualified} '
                                f'ADD COLUMN IF NOT EXISTS "{fts_col}" {fts_type}'
                            )
                            logger.info(f"Adding FTS column {fts_col} to {table_name}")
                            await conn.execute(alter_sql)
                            migrations.append(alter_sql)
                    idx_name = index_name(table_name, f"{base_col}_tsv_idx")
                    if self._stored_identifier(f"{base_col}_tsv") not in gin_columns:
                        idx_sql = (
                            f'CREATE INDEX IF NOT EXISTS '
                            f'"{idx_name}" ON {qualified} '
                            f'USING GIN ("{base_col}_tsv")'
                        )
                        await conn.execute(idx_sql)
                        migrations.append(idx_sql)

            migrations += await self._add_reference_columns(
                conn, table_name, qualified, fields, usage, existing_columns,
            )

            if migrations:
                # Record the migration (keyed on namespace + template_value +
                # version — see create_table).
                migration_sql = ";\n".join(migrations)
                await conn.execute(
                    """
                    INSERT INTO public._wip_schema_migrations
                        (namespace, template_value, template_version, migration_sql)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (namespace, template_value, template_version) DO UPDATE
                    SET migration_sql = _wip_schema_migrations.migration_sql || E'\n' || $4,
                        applied_at = NOW()
                    """,
                    namespace,
                    template_value,
                    template_version,
                    migration_sql,
                )

        migrations += await self._widen_integer_columns(
            namespace, template_value, fields, config, usage,
        )
        return migrations

    async def _widen_integer_columns(
        self,
        namespace: str,
        template_value: str,
        fields: list[TemplateField],
        config: ReportingConfig | None,
        usage: str,
    ) -> list[str]:
        """Widen integer-field columns created as int4 to int8, on every
        version table of the template at once.

        Integer fields used to map to INTEGER (int4). The entity views read
        these columns, and keep a column only when its type is the same in
        every version table, so all of them change together, with the
        views dropped and rebuilt around it. A dependent the platform does
        not know (a hand-made view) makes PostgreSQL refuse: logged, and
        the columns stay as they were.
        """
        system = self.system_columns(usage)
        wanted = {
            f"data_{col}" if field.name in system else col
            for field in fields
            for col, col_type in self._generate_column_ddl(field)
            if col_type == "BIGINT"
        }
        if not wanted:
            return []
        schema = self.schema_for(namespace)
        version_tables = await self.list_version_tables(namespace, template_value, config)
        base = self.get_table_name(template_value, config)
        async with self.pool.acquire() as conn:
            narrow = await conn.fetch(
                """
                SELECT table_name, column_name FROM information_schema.columns
                WHERE table_schema = $1 AND table_name = ANY($2::text[])
                  AND data_type = 'integer' AND column_name = ANY($3::text[])
                """,
                schema, list(version_tables.values()),
                [self._stored_identifier(c) for c in wanted],
            )
            if not narrow:
                return []
            statements = [
                f'ALTER TABLE "{schema}"."{r["table_name"]}" '
                f'ALTER COLUMN "{r["column_name"]}" TYPE BIGINT'
                for r in narrow
            ]
            if not await self._alter_under_dropped_views(conn, namespace, schema, base, statements):
                return []
        await self.ensure_views_for_template(namespace, template_value, config)
        logger.info(f'Widened {len(statements)} integer column(s) of "{schema}"."{base}" to BIGINT')
        return statements

    async def _rebuild_views_if_stale(
        self, namespace: str, template_value: str, config: ReportingConfig | None,
        migrations: list[str],
    ) -> None:
        """The views read the tables' columns: rebuild them when a column
        changed, or when they are missing (a rebuild that failed before is
        retried here, not only when a table is created)."""
        base = self.get_table_name(template_value, config)
        schema = self.schema_for(namespace)
        if migrations or await self.relation_kind(schema, self.entities_view_for_base(base)) is None:
            await self.ensure_views_for_template(namespace, template_value, config)

    async def _ensure_term_refs_index(
        self, conn: asyncpg.Connection, schema: str, table_name: str, qualified: str,
        existing_columns: set[str],
    ) -> list[str]:
        """Tables created before the term_references_json index get it here,
        once per table and process: the lookup of the documents holding a term
        is a containment scan, unbounded without it. Only a column no GIN
        index covers gets one, whatever an existing index is called, and the
        statement is recorded, as for the FTS indexes."""
        key = (schema, table_name)
        if key in self._term_refs_index_checked or "term_references_json" not in existing_columns:
            return []
        idx_name = index_name(table_name, "term_refs_idx")
        statements: list[str] = []
        if "term_references_json" not in await self._gin_indexed_columns(
            conn, schema, table_name
        ):
            idx_sql = (
                f'CREATE INDEX IF NOT EXISTS "{idx_name}" ON {qualified} '
                "USING GIN (term_references_json jsonb_path_ops)"
            )
            await conn.execute(idx_sql)
            statements.append(idx_sql)
        self._term_refs_index_checked.add(key)
        return statements

    @staticmethod
    async def _add_revision_column(
        conn: asyncpg.Connection, qualified: str, existing_columns: set[str],
    ) -> list[str]:
        """The revision column came after these tables: add it where missing
        (its rows read as their version until rewritten)."""
        if REVISION_COLUMN in existing_columns:
            return []
        alter_sql = f'ALTER TABLE {qualified} ADD COLUMN IF NOT EXISTS "{REVISION_COLUMN}" INTEGER'
        await conn.execute(alter_sql)
        return [alter_sql]

    async def _alter_under_dropped_views(
        self, conn: asyncpg.Connection, namespace: str, schema: str, base: str,
        statements: list[str],
    ) -> bool:
        """Run ALTERs on an entity's tables with its views and the
        namespace's registered views dropped, in one transaction. False (and
        the registered views put back) when PostgreSQL refuses — a dependent
        view the platform does not know."""
        try:
            async with conn.transaction():
                await self.drop_registered_views(namespace, conn)
                await conn.execute(
                    f'DROP VIEW IF EXISTS "{schema}"."{self.entities_view_for_base(base)}"'
                )
                if await self.relation_kind(schema, base) == "view":
                    await conn.execute(f'DROP VIEW IF EXISTS "{schema}"."{base}"')
                for sql in statements:
                    await conn.execute(sql)
        except asyncpg.PostgresError as e:
            logger.warning(f'Integer columns of "{schema}"."{base}" stay int4: {e}')
            await self.recreate_registered_views(namespace)
            return False
        return True

    async def _drop_retired_terminology_columns(self, qualified: str) -> None:
        """Drop the `extensible` column from a terminologies table created
        before def-store removed the field, once per table per process.

        A registered reporting view that selects it blocks the drop (no
        CASCADE: a view is never dropped behind its owner's back); the column
        then stays, unwritten, and a warning says why.
        """
        if qualified in self._retired_columns_checked:
            return
        self._retired_columns_checked.add(qualified)
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(f'ALTER TABLE {qualified} DROP COLUMN IF EXISTS "extensible"')  # nosec B608  # identifier from ensure_schema
        except Exception as e:
            logger.warning(f"Could not drop {qualified}.extensible (kept, no longer written): {e}")

    async def ensure_terminologies_table(self, namespace: str) -> str:
        """
        Ensure the terminologies table exists in the namespace's schema.

        Fixed-schema table for syncing terminologies from the Def-Store.

        Returns:
            The schema-qualified table reference ("<ns>"."terminologies").
        """
        schema = await self.ensure_schema(namespace)
        table_name = "terminologies"
        qualified = f'"{schema}"."{table_name}"'

        if await self.table_exists(schema, table_name):
            await self._drop_retired_terminology_columns(qualified)
            return qualified

        ddl = f"""
CREATE TABLE IF NOT EXISTS {qualified} (
    "terminology_id" TEXT NOT NULL,
    "namespace" VARCHAR(255) NOT NULL DEFAULT 'wip',
    "value" TEXT NOT NULL,
    "label" TEXT,
    "description" TEXT,
    "case_sensitive" BOOLEAN DEFAULT FALSE,
    "allow_multiple" BOOLEAN DEFAULT FALSE,
    "mutable" BOOLEAN NOT NULL DEFAULT FALSE,
    "status" VARCHAR(20) NOT NULL DEFAULT 'active',
    "term_count" INTEGER DEFAULT 0,
    "created_at" TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    "created_by" TEXT,
    "updated_at" TIMESTAMP WITH TIME ZONE,
    "updated_by" TEXT,
    PRIMARY KEY ("namespace", "terminology_id")
);

CREATE INDEX IF NOT EXISTS "{table_name}_ns_value_idx"
  ON {qualified}("namespace", "value");
CREATE INDEX IF NOT EXISTS "{table_name}_ns_status_idx"
  ON {qualified}("namespace", "status");
"""

        async with self.pool.acquire() as conn:
            await conn.execute(ddl)

        logger.info(f"Created {qualified} table")
        return qualified

    async def ensure_templates_table(self, namespace: str) -> str:
        """
        Ensure the templates metadata table exists in the namespace's schema.

        Fixed-schema table for syncing template status from the Template-Store.

        Returns:
            The schema-qualified table reference ("<ns>"."templates").
        """
        schema = await self.ensure_schema(namespace)
        table_name = "templates"
        qualified = f'"{schema}"."{table_name}"'

        if await self.table_exists(schema, table_name):
            return qualified

        ddl = f"""
CREATE TABLE IF NOT EXISTS {qualified} (
    "template_id" TEXT NOT NULL,
    "namespace" VARCHAR(255) NOT NULL DEFAULT 'wip',
    "value" TEXT NOT NULL,
    "label" TEXT,
    "description" TEXT,
    "version" INTEGER NOT NULL DEFAULT 1,
    "status" VARCHAR(20) NOT NULL DEFAULT 'active',
    "extends" TEXT,
    "extends_version" INTEGER,
    "created_at" TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    "created_by" TEXT,
    "updated_at" TIMESTAMP WITH TIME ZONE,
    "updated_by" TEXT,
    PRIMARY KEY ("namespace", "template_id")
);

CREATE INDEX IF NOT EXISTS "{table_name}_ns_value_idx"
  ON {qualified}("namespace", "value");
CREATE INDEX IF NOT EXISTS "{table_name}_ns_status_idx"
  ON {qualified}("namespace", "status");
"""

        async with self.pool.acquire() as conn:
            await conn.execute(ddl)

        logger.info(f"Created {qualified} table")
        return qualified

    async def ensure_terms_table(self, namespace: str) -> str:
        """
        Ensure the terms table exists in the namespace's schema.

        Fixed-schema table for syncing terms from the Def-Store.

        Returns:
            The schema-qualified table reference ("<ns>"."terms").
        """
        schema = await self.ensure_schema(namespace)
        table_name = "terms"
        qualified = f'"{schema}"."{table_name}"'

        if await self.table_exists(schema, table_name):
            return qualified

        ddl = f"""
CREATE TABLE IF NOT EXISTS {qualified} (
    "term_id" TEXT NOT NULL,
    "namespace" VARCHAR(255) NOT NULL DEFAULT 'wip',
    "terminology_id" TEXT NOT NULL,
    "terminology_value" TEXT,
    "value" TEXT NOT NULL,
    "aliases" JSONB DEFAULT '[]'::jsonb,
    "label" TEXT,
    "description" TEXT,
    "sort_order" INTEGER DEFAULT 0,
    "parent_term_id" TEXT,
    "status" VARCHAR(20) NOT NULL DEFAULT 'active',
    "deprecated_reason" TEXT,
    "replaced_by_term_id" TEXT,
    "created_at" TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    "created_by" TEXT,
    "updated_at" TIMESTAMP WITH TIME ZONE,
    "updated_by" TEXT,
    PRIMARY KEY ("namespace", "term_id")
);

CREATE INDEX IF NOT EXISTS "{table_name}_ns_terminology_idx"
  ON {qualified}("namespace", "terminology_id");
CREATE INDEX IF NOT EXISTS "{table_name}_ns_value_idx"
  ON {qualified}("namespace", "value");
CREATE INDEX IF NOT EXISTS "{table_name}_ns_status_idx"
  ON {qualified}("namespace", "status");
CREATE INDEX IF NOT EXISTS "{table_name}_ns_parent_idx"
  ON {qualified}("namespace", "parent_term_id");
"""

        async with self.pool.acquire() as conn:
            await conn.execute(ddl)

        logger.info(f"Created {qualified} table")
        return qualified

    async def ensure_term_names_table(self, namespace: str) -> str:
        """
        Ensure the term_names table exists in the namespace's schema.

        One row per term name (typed aliases, trade names, translated
        labels) — the queryable surface for name-based lookups and ranked
        search, so no app has to unnest the terms table's aliases jsonb.
        Rows are replaced wholesale per term on sync (a term's names are a
        set, not independently keyed rows).

        Returns:
            The schema-qualified table reference ("<ns>"."term_names").
        """
        schema = await self.ensure_schema(namespace)
        table_name = "term_names"
        qualified = f'"{schema}"."{table_name}"'

        if await self.table_exists(schema, table_name):
            return qualified

        ddl = f"""
CREATE TABLE IF NOT EXISTS {qualified} (
    "namespace" VARCHAR(255) NOT NULL DEFAULT 'wip',
    "term_id" TEXT NOT NULL,
    "terminology_id" TEXT NOT NULL,
    "value" TEXT NOT NULL,
    "type" TEXT,
    "language" VARCHAR(16),
    "source" TEXT,
    "preferred" BOOLEAN NOT NULL DEFAULT FALSE
);

CREATE INDEX IF NOT EXISTS "{table_name}_ns_term_idx"
  ON {qualified}("namespace", "term_id");
CREATE INDEX IF NOT EXISTS "{table_name}_ns_terminology_value_idx"
  ON {qualified}("namespace", "terminology_id", lower("value"));
"""

        async with self.pool.acquire() as conn:
            await conn.execute(ddl)

        logger.info(f"Created {qualified} table")
        return qualified

    async def ensure_term_closure_table(self, namespace: str) -> str:
        """
        Ensure the term_closure table exists in the namespace's schema.

        The platform-maintained transitive closure over term relations
        (plus parent_term_id links as is_a), one row per
        (ancestor, descendant, relation_type) with the shortest-path
        depth, reflexive rows included — a subtree lookup is an index
        range scan, never query-time recursion. Rebuilt wholesale per
        namespace by the closure maintainer.

        Returns:
            The schema-qualified table reference ("<ns>"."term_closure").
        """
        schema = await self.ensure_schema(namespace)
        table_name = "term_closure"
        qualified = f'"{schema}"."{table_name}"'

        if await self.table_exists(schema, table_name):
            return qualified

        ddl = f"""
CREATE TABLE IF NOT EXISTS {qualified} (
    "namespace" VARCHAR(255) NOT NULL DEFAULT 'wip',
    "relation_type" TEXT NOT NULL,
    "ancestor_id" TEXT NOT NULL,
    "descendant_id" TEXT NOT NULL,
    "depth" INTEGER NOT NULL,
    "ancestor_terminology_id" TEXT,
    "descendant_terminology_id" TEXT
);

CREATE INDEX IF NOT EXISTS "{table_name}_ns_ancestor_idx"
  ON {qualified}("namespace", "ancestor_id", "relation_type");
CREATE INDEX IF NOT EXISTS "{table_name}_ns_descendant_idx"
  ON {qualified}("namespace", "descendant_id", "relation_type");
"""

        async with self.pool.acquire() as conn:
            await conn.execute(ddl)

        logger.info(f"Created {qualified} table")
        return qualified

    async def ensure_term_relations_table(self, namespace: str) -> str:
        """
        Ensure the term_relations table exists in the namespace's schema.

        This is a fixed-schema table (not template-driven) for syncing
        ontology term-relations from the Def-Store.

        Returns:
            The schema-qualified table reference ("<ns>"."term_relations").
        """
        schema = await self.ensure_schema(namespace)
        table_name = "term_relations"
        qualified = f'"{schema}"."{table_name}"'

        if await self.table_exists(schema, table_name):
            return qualified

        ddl = f"""
CREATE TABLE IF NOT EXISTS {qualified} (
    "namespace" VARCHAR(255) NOT NULL DEFAULT 'wip',
    "source_term_id" TEXT NOT NULL,
    "target_term_id" TEXT NOT NULL,
    "relation_type" TEXT NOT NULL,
    "source_term_value" TEXT,
    "target_term_value" TEXT,
    "source_terminology_id" TEXT,
    "target_terminology_id" TEXT,
    "metadata" JSONB DEFAULT '{{}}'::jsonb,
    "status" VARCHAR(20) NOT NULL DEFAULT 'active',
    "created_at" TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    "created_by" TEXT,
    PRIMARY KEY ("namespace", "source_term_id", "target_term_id", "relation_type")
);

-- Indexes for efficient traversal queries
CREATE INDEX IF NOT EXISTS "{table_name}_ns_source_type_idx"
  ON {qualified}("namespace", "source_term_id", "relation_type");
CREATE INDEX IF NOT EXISTS "{table_name}_ns_target_type_idx"
  ON {qualified}("namespace", "target_term_id", "relation_type");
CREATE INDEX IF NOT EXISTS "{table_name}_ns_status_idx"
  ON {qualified}("namespace", "status");
CREATE INDEX IF NOT EXISTS "{table_name}_ns_source_terminology_idx"
  ON {qualified}("namespace", "source_terminology_id");
CREATE INDEX IF NOT EXISTS "{table_name}_ns_target_terminology_idx"
  ON {qualified}("namespace", "target_terminology_id");
"""

        async with self.pool.acquire() as conn:
            await conn.execute(ddl)

        logger.info(f"Created {qualified} table")
        return qualified

    async def ensure_table_for_template(
        self,
        namespace: str,
        template: dict[str, Any],
        *,
        cached: bool = True,
    ) -> str:
        """
        Ensure a table exists for a template in a namespace's schema.

        The table lives in the schema of the *document's* namespace (passed in),
        not the template's — a template shared from another namespace still
        materialises one reporting table per namespace whose documents use it.

        A template version's table shape never changes (a template change is a
        new version, so a new table), so once a version's table is ensured the
        catalog checks are skipped for the rest of the process: they were about
        40% of a document event's handling time. With cached=False the checks
        always run and refresh the entry — for rare paths (batch sync, template
        events) that should also repair tables changed outside reporting-sync.
        Changes made by reporting-sync itself evict entries (namespace
        deletion, force rebuild); a write that fails on a missing table or
        column should call forget_ensured_table and retry.

        Args:
            namespace: The document's namespace (→ its PostgreSQL schema).
            template: Full template definition from Template Store
            cached: Use (and fill) the per-process ensured-table cache.

        Returns:
            The schema-qualified table reference ('"<ns>"."doc_<value>"'),
            or "" when the template's reporting config disables sync.
        """
        template_value = template["value"]
        template_version = template.get("version", 1)
        key = self._ensured_key(namespace, template)
        ensured = self._ensured_tables()
        if cached and key in ensured:
            return ensured[key]
        # Read before the first await: an eviction of the namespace while this
        # ensure runs (a close, a drop, a force rebuild) moves the count, and
        # the answer is then returned without being cached.
        evictions = self._evictions()
        evictions_at_start = evictions.get(namespace, 0)
        fields_data = template.get("fields", [])

        # Parse fields
        fields = []
        fields.extend(self.parse_template_fields(fields_data))

        # Parse reporting config if present
        reporting_data = template.get("reporting", {})
        config = ReportingConfig(**reporting_data) if reporting_data else None

        # Check if sync is enabled
        if config and not config.syncs:
            logger.info(f"Sync disabled for template {template_value}, skipping table creation")
            return ""

        # Through ensure_schema even for a table that exists: it refuses a
        # closed or deleted namespace (NamespaceDeletedError), so no sync
        # writes into a schema whose deletion has begun. An existing schema
        # costs one catalog read.
        schema = await self.ensure_schema(namespace)
        table_name = self.get_table_name(template_value, config, template_version)

        usage = template.get("usage", "entity")
        identity_fields = template.get("identity_fields") or []

        if await self.table_exists(schema, table_name):
            migrations = await self.update_table_schema(
                namespace, template_value, template_version, fields, config,
                usage=usage, identity_fields=identity_fields,
                table_known_to_exist=True,
            )
            if migrations:
                columns = sum("ADD COLUMN" in m for m in migrations)
                indexes = sum(m.startswith("CREATE") and " INDEX " in m for m in migrations)
                logger.info(
                    f"Updated table {table_name}: {columns} column(s) added, "
                    f"{indexes} index(es) created, {len(migrations)} statement(s)"
                )
            await self._rebuild_views_if_stale(namespace, template_value, config, migrations)
        else:
            await self.create_table(
                namespace, template_value, template_version, fields, config,
                usage=usage, identity_fields=identity_fields,
            )
            # The new table lands at today's types while its older siblings can
            # predate them (integer fields mapped to int4 before), and a view
            # keeps a column only at the one type every version table shares:
            # widening first keeps the column instead of dropping it. Widening
            # rebuilt the views itself when it changed anything, and a new
            # version table changes the entity's union membership either way, so
            # the views are rebuilt once per branch.
            if not await self._widen_integer_columns(namespace, template_value, fields, config, usage):
                await self.ensure_views_for_template(namespace, template_value, config)

        # Return the schema-qualified reference to this VERSION's table
        # ("<ns>"."doc_<value>__v<N>") so callers build SQL against it
        # directly, without re-deriving the schema.
        qualified = self.qualified_name(namespace, template_value, config, template_version)
        if evictions.get(namespace, 0) == evictions_at_start:
            ensured[key] = qualified
        return qualified

    @staticmethod
    def _ensured_key(namespace: str, template: dict[str, Any]) -> tuple[str, str, int]:
        # template_id, not value: two same-valued templates (one shared from
        # another namespace) can feed one table, and each must be ensured.
        return (
            namespace,
            str(template.get("template_id") or template["value"]),
            int(template.get("version", 1)),
        )

    def _ensured_entry(
        self,
    ) -> tuple[asyncpg.Pool, dict[tuple[str, str, int], str], dict[str, int]]:
        entry = _ENSURED_TABLES.get(id(self.pool))
        if entry is None or entry[0] is not self.pool:
            entry = (self.pool, {}, {})
            _ENSURED_TABLES[id(self.pool)] = entry
        return entry

    def _ensured_tables(self) -> dict[tuple[str, str, int], str]:
        return self._ensured_entry()[1]

    def _evictions(self) -> dict[str, int]:
        """How often each namespace's entries were evicted (_forget_ensured)."""
        return self._ensured_entry()[2]

    def forget_ensured_table(self, namespace: str, template: dict[str, Any]) -> None:
        """Drop one template version's cache entry, so its next ensure checks
        the catalog again."""
        self._ensured_tables().pop(self._ensured_key(namespace, template), None)

    def _forget_ensured(self, namespace: str, base_table: str | None = None) -> None:
        """Drop the namespace's cache entries — all, or only one template's
        (its bare table name and its <base>__v<N> version tables). Counts the
        eviction, so an ensure of the namespace already running does not
        store its answer afterwards."""
        evictions = self._evictions()
        evictions[namespace] = evictions.get(namespace, 0) + 1
        ensured = self._ensured_tables()
        schema_prefix = f'"{self.schema_for(namespace)}".'
        for key, qualified in list(ensured.items()):
            if key[0] != namespace:
                continue
            table = qualified.removeprefix(schema_prefix).strip('"')
            if base_table is None or table == base_table or table.startswith(f"{base_table}__v"):
                del ensured[key]

    async def list_version_tables(
        self, namespace: str, template_value: str,
        config: ReportingConfig | None = None,
    ) -> dict[int, str]:
        """The physical per-version tables present for a template: {version: table_name}.

        Discovered from information_schema, so it reflects what actually
        exists — the view builders and parity both consume this rather than
        re-deriving membership from template metadata.
        """
        schema = self.schema_for(namespace)
        base = self.get_table_name(template_value, config)
        # LIKE-escape the base (underscores are LIKE wildcards).
        escaped = base.replace("\\", "\\\\").replace("_", "\\_").replace("%", "\\%")
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                r"""
                SELECT table_name FROM information_schema.tables
                WHERE table_schema = $1
                  AND table_type = 'BASE TABLE'
                  AND table_name LIKE $2 || '\_\_v%'
                """,
                schema,
                escaped,
            )
        out: dict[int, str] = {}
        prefix = f"{base}__v"
        for row in rows:
            name = row["table_name"]
            suffix = name[len(prefix):]
            if name.startswith(prefix) and suffix.isdigit():
                out[int(suffix)] = name
        return out

    async def relation_kind(self, schema: str, name: str) -> str | None:
        """'table' | 'view' | None for a relation in a schema."""
        async with self.pool.acquire() as conn:
            kind = await conn.fetchval(
                """
                SELECT c.relkind FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = $1 AND c.relname = $2
                """,
                schema,
                name,
            )
        if kind is None:
            return None
        # asyncpg returns the "char" relkind as bytes.
        kind_s = kind.decode() if isinstance(kind, bytes) else str(kind)
        return {"r": "table", "v": "view"}.get(kind_s, kind_s)

    async def _shared_columns(
        self, schema: str, tables: list[str]
    ) -> list[tuple[str, str]]:
        """Columns present in EVERY listed table with an identical data type,
        in the column order of the newest table. Generated tsvector columns
        are excluded — full-text search targets the physical tables.

        This intersection IS the identity core plus the provably-unchanged
        columns: identity_fields and their types are immutable across
        versions (template-store refuses changing either), so their columns
        survive; anything typed differently between versions drops out,
        keeping the union honest. A template whose identity field changed
        type before that rule loses the column here.
        """
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT table_name, column_name, data_type, ordinal_position,
                       is_generated
                FROM information_schema.columns
                WHERE table_schema = $1 AND table_name = ANY($2::text[])
                ORDER BY table_name, ordinal_position
                """,
                schema,
                tables,
            )
        per_table: dict[str, dict[str, str]] = {t: {} for t in tables}
        order_source: list[str] = []
        for row in rows:
            if row["is_generated"] == "ALWAYS":
                continue
            per_table[row["table_name"]][row["column_name"]] = row["data_type"]
        # Column order follows the last table in sorted-by-version order —
        # callers pass tables sorted ascending, so the newest version wins.
        if tables:
            newest = tables[-1]
            order_source = [
                r["column_name"] for r in rows
                if r["table_name"] == newest and r["is_generated"] != "ALWAYS"
            ]
        shared: list[tuple[str, str]] = []
        for col in order_source:
            dtype = per_table[tables[-1]][col]
            if all(per_table[t].get(col) == dtype for t in tables):
                shared.append((col, dtype))
        return shared

    async def registered_views(
        self, namespace: str, conn: asyncpg.Connection | None = None
    ) -> list[tuple[str, str]]:
        """(view_name, view_sql) rows registered for a namespace via the
        views endpoint, oldest registration first (so recreation replays
        them in the order they were layered)."""
        sql = (
            "SELECT view_name, view_sql FROM public._wip_views "
            "WHERE namespace = $1 ORDER BY registered_at, view_name"
        )
        if conn is not None:
            rows = await conn.fetch(sql, namespace)
        else:
            async with self.pool.acquire() as conn2:
                rows = await conn2.fetch(sql, namespace)
        return [(r["view_name"], r["view_sql"]) for r in rows]

    async def drop_registered_views(
        self, namespace: str, conn: asyncpg.Connection
    ) -> list[str]:
        """Drop the namespace's registered views ahead of an entity-view
        rebuild, on the caller's connection (joining its transaction).

        Registered views commonly SELECT from the entity views, and those
        are dropped WITHOUT CASCADE by design — an unknown dependent must
        fail loudly, never vanish silently. Registered views are *known*
        dependents, so they move out of the way first; the caller recreates
        them after the rebuild via ``recreate_registered_views``. Multi-pass
        because registered views may depend on each other; each DROP runs in
        a savepoint so one failure doesn't abort the enclosing transaction.
        A view that still cannot be dropped after the passes is left in
        place — the caller's own DROP then fails loudly, preserving the
        unknown-dependent doctrine.
        """
        names = [n for n, _ in await self.registered_views(namespace, conn)]
        if not names:
            return []
        schema = self.schema_for(namespace)
        # Newest first: dependents are typically registered after what they
        # depend on, so reverse order usually succeeds in one pass.
        remaining = list(reversed(names))
        dropped: list[str] = []
        for _ in range(len(remaining)):
            still: list[str] = []
            for name in remaining:
                try:
                    async with conn.transaction():  # savepoint
                        await conn.execute(
                            f'DROP VIEW IF EXISTS "{schema}"."{self._safe_ident(name)}"'
                        )
                    dropped.append(name)
                except asyncpg.PostgresError:
                    still.append(name)
            if not still:
                break
            remaining = still
        else:
            logger.warning(
                f"Registered view(s) {remaining} in {schema!r} could not be "
                f"dropped before rebuild (non-registered dependents?)"
            )
        return dropped

    async def recreate_registered_views(self, namespace: str) -> tuple[int, int]:
        """Recreate the namespace's registered views, best-effort.

        Skips views that already exist (a plain restart leaves them in
        place, and a view's definition only changes through the endpoint,
        which drops and recreates it itself). Multi-pass so views that
        depend on other registered views land once their dependency
        exists. Each CREATE runs with search_path set to the namespace
        schema plus public, matching registration-time name resolution.
        A definition that does not validate right now (e.g. its source
        tables have not been re-synced yet) is logged and skipped — it
        stays in the bookkeeping table and comes back on the next rebuild,
        restart, or bootstrap re-registration. Returns (present, failed).
        """
        views = await self.registered_views(namespace)
        if not views:
            return (0, 0)
        schema = self.schema_for(namespace)
        remaining = list(views)
        present = 0
        last_errors: dict[str, str] = {}
        for _ in range(len(views)):
            still: list[tuple[str, str]] = []
            for name, view_sql in remaining:
                try:
                    safe_name = self._safe_ident(name)
                    if await self.relation_kind(schema, name) == "view":
                        # Views registered before they read with the
                        # reader's privileges are switched over here.
                        async with self.pool.acquire() as conn:
                            await conn.execute(
                                f'ALTER VIEW "{schema}"."{safe_name}" '
                                f"SET ({REGISTERED_VIEW_OPTIONS})"
                            )
                        present += 1
                        continue
                    async with self.pool.acquire() as conn, conn.transaction():
                        await conn.execute(
                            f'SET LOCAL search_path = "{schema}", public'
                        )
                        await conn.execute(
                            f'CREATE VIEW "{schema}"."{safe_name}" '
                            f"WITH ({REGISTERED_VIEW_OPTIONS}) AS {view_sql}"
                        )
                    present += 1
                except (asyncpg.PostgresError, ValueError) as e:
                    last_errors[name] = str(e)
                    still.append((name, view_sql))
            if not still:
                break
            remaining = still
        else:
            for name, _sql in remaining:
                logger.warning(
                    f'Could not recreate registered view "{schema}"."{name}": '
                    f"{last_errors.get(name)}"
                )
            return (present, len(remaining))
        return (present, 0)

    async def ensure_views_for_template(
        self,
        namespace: str,
        template_value: str,
        config: ReportingConfig | None = None,
    ) -> str | None:
        """(Re)build the entity views over the per-version tables.

        Two views, both plain (never materialized — a refresh lifecycle
        would be a new way to serve authoritative-looking stale data):

        - ``<base>__entities`` — always the identity-core view: the typed
          intersection of all version tables' columns, UNION ALL.
        - ``<base>`` (the bare name) — the default query surface. Identity
          core by default; when the template opts in via
          ``reporting.cross_version_view`` it additionally carries the
          declared column mappings over the selected versions.

        Returns a warning string (and builds nothing) when the bare name is
        occupied by a pre-split physical TABLE — the legacy single-table
        layout. That table shadows the entity view; remediation is an
        explicit rebuild (drop the legacy table, then batch sync), surfaced
        through parity as ``legacy_table`` rather than auto-dropped here.
        """
        schema = self.schema_for(namespace)
        base = self.get_table_name(template_value, config)
        version_tables = await self.list_version_tables(namespace, template_value, config)
        if not version_tables:
            return None

        legacy_kind = await self.relation_kind(schema, base)
        if legacy_kind == "table":
            msg = (
                f'"{schema}"."{base}" is a pre-split physical table shadowing '
                f"the entity view — drop it and re-run the batch sync to "
                f"migrate to per-version tables"
            )
            logger.warning(msg)
            return msg

        ordered_versions = sorted(version_tables)
        tables = [version_tables[v] for v in ordered_versions]
        shared = await self._shared_columns(schema, tables)
        if not shared:
            return None
        col_list = ", ".join(f'"{c}"' for c, _t in shared)

        selects = [
            f'SELECT {col_list} FROM "{schema}"."{t}"' for t in tables  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
        ]
        union_sql = "\nUNION ALL\n".join(selects)

        cv = getattr(config, "cross_version_view", None) if config else None
        bare_sql = (
            await self._cross_version_sql(schema, version_tables, ordered_versions, cv)
            if cv else None
        ) or union_sql

        await self._rebuild_entity_views(
            namespace, schema, base, union_sql, bare_sql,
            replace_bare=legacy_kind in (None, "view"),
        )
        logger.info(
            f'Rebuilt entity views for "{schema}"."{base}" over versions '
            f"{ordered_versions}"
        )
        return None

    async def _rebuild_entity_views(
        self,
        namespace: str,
        schema: str,
        base: str,
        union_sql: str,
        bare_sql: str,
        *,
        replace_bare: bool,
    ) -> None:
        """Replace the __entities view and, unless another kind of relation
        holds the bare name, the bare view, in one transaction.

        Registered views typically SELECT from the entity views being rebuilt
        here; as known dependents they are dropped first and recreated after
        the rebuild commits (best-effort).
        """
        entities_view = self.entities_view_for_base(base)
        async with self.pool.acquire() as conn, conn.transaction():
            await self.drop_registered_views(namespace, conn)
            await conn.execute(f'DROP VIEW IF EXISTS "{schema}"."{entities_view}"')
            await conn.execute(
                f'CREATE VIEW "{schema}"."{entities_view}" AS\n{union_sql}'
            )
            if replace_bare:
                await conn.execute(f'DROP VIEW IF EXISTS "{schema}"."{base}"')
                await conn.execute(
                    f'CREATE VIEW "{schema}"."{base}" AS\n{bare_sql}'
                )
        await self.recreate_registered_views(namespace)

    async def _cross_version_sql(
        self,
        schema: str,
        version_tables: dict[int, str],
        ordered_versions: list[int],
        cv: Any,
    ) -> str | None:
        """The bare view's SQL under a cross_version_view opt-in: the shared
        columns of the selected versions plus each declared column mapping
        not already shared. None when no version is selected."""
        selected = _selected_versions(cv, ordered_versions)
        if not selected:
            return None
        sel_tables = [version_tables[v] for v in selected]
        shared_sel = await self._shared_columns(schema, sel_tables)
        mapped = _column_mappings(cv, {c for c, _t in shared_sel})
        col_types = await self._table_column_types(schema, sel_tables)
        mapped_types = _mapped_column_types(mapped, sel_tables, col_types)
        shared_cols_sql = ", ".join(f'"{c}"' for c, _t in shared_sel)
        return "\nUNION ALL\n".join(
            _cross_version_select(schema, t, shared_cols_sql, mapped, mapped_types, col_types[t])
            for t in sel_tables
        )

    async def _table_column_types(self, schema: str, tables: list[str]) -> dict[str, dict[str, str]]:
        """{table: {column: data_type}} for the given tables."""
        async with self.pool.acquire() as conn:
            type_rows = await conn.fetch(
                """
                SELECT table_name, column_name, data_type
                FROM information_schema.columns
                WHERE table_schema = $1 AND table_name = ANY($2::text[])
                """,
                schema,
                tables,
            )
        col_types: dict[str, dict[str, str]] = {t: {} for t in tables}
        for row in type_rows:
            col_types[row["table_name"]][row["column_name"]] = row["data_type"]
        return col_types

    async def delete_from_sibling_version_tables(
        self,
        namespace: str,
        template_value: str,
        config: ReportingConfig | None,
        keep_version: int,
        document_id: str,
        keep_revision: int | None = None,
    ) -> int:
        """Keep one live row per document across the version tables: its
        latest write.

        The latest_only strategy keeps one live row per document; when an
        update validates against a newer template version the row MOVES
        tables (pin-to-what-validated), so the upsert into the new table
        must be paired with a delete from the siblings or the entity views
        would show the document twice.

        A document can also have several active versions at once (a merge
        restore that keeps older versions), synced in any order. So the row
        just written in ``keep_version``'s table (write counter
        ``keep_revision``) removes only OLDER writes from the siblings; if a
        sibling holds a newer one, the row just written is the one removed.
        Without ``keep_revision`` every sibling row goes. Returns the rows
        deleted.
        """
        version_tables = await self.list_version_tables(namespace, template_value, config)
        schema = self.schema_for(namespace)
        siblings = [t for v, t in version_tables.items() if v != keep_version]
        if not siblings:
            return 0
        async with self.pool.acquire() as conn, conn.transaction():
            if keep_revision is not None:
                newest = await _newest_write(conn, schema, siblings, document_id)
                if newest is not None and newest > keep_revision:
                    # A sibling holds a newer write: the row just written goes.
                    keep_table = version_tables.get(keep_version)
                    return await _delete_document_rows(
                        conn, schema, [keep_table] if keep_table else [], document_id, None,
                    )
            return await _delete_document_rows(conn, schema, siblings, document_id, keep_revision)

    async def delete_template_rows(
        self,
        template_value: str,
        config: ReportingConfig | None,
        template_id: str,
    ) -> int:
        """Delete the rows one template synced, from every open namespace
        schema, and return how many went.

        A template's documents can live in other namespaces than its own, and
        each lands in its own namespace's schema, so every open schema is
        swept. The tables are found by the template's table name, which
        another template can share (``reporting.table_name``, or the same
        value); only the rows carrying this ``template_id`` are deleted. The
        tables and their views stay.
        """
        deleted = 0
        for schema in await self.open_namespace_schemas():
            tables = await self.list_version_tables(schema, template_value, config)
            if not tables:
                continue
            async with self.pool.acquire() as conn, conn.transaction():
                for table in tables.values():
                    result = await conn.execute(
                        f'DELETE FROM "{schema}"."{table}" WHERE template_id = $1',  # nosec B608  # identifiers from list_version_tables, value bound
                        template_id,
                    )
                    with contextlib.suppress(ValueError, IndexError):
                        deleted += int(result.split()[-1])
        return deleted

    async def drop_relations_for_template(
        self,
        namespace: str,
        template_value: str,
        config: ReportingConfig | None = None,
    ) -> list[str]:
        """Drop every reporting relation for a template in ONE namespace's
        schema: the entity views, all per-version tables, and — if present —
        a legacy pre-split physical table occupying the bare name (the shape
        ``ensure_views_for_template`` can only report, never fix).

        This is the destructive half of a force rebuild: mis-shaped DDL
        (e.g. a table created from a same-valued foreign template) cannot be
        healed by upserts, only by drop-and-recreate. Namespace-scoped by
        design — table names derive from the template VALUE, not the
        template_id, so a cross-schema sweep could destroy tables belonging
        to a different template that shares the value.

        Views are dropped explicitly before their tables rather than via
        CASCADE: a dependent relation this method does not know about (a
        user-created view over a version table) makes the transaction fail
        loudly instead of being silently cascaded away.

        Returns the dropped relation names, schema-qualified. All-or-nothing
        (single transaction).
        """
        schema = self.schema_for(namespace)
        base = self.get_table_name(template_value, config)
        entities_view = self.entities_view_for_base(base)
        version_tables = await self.list_version_tables(namespace, template_value, config)
        entities_kind = await self.relation_kind(schema, entities_view)
        bare_kind = await self.relation_kind(schema, base)

        dropped: list[str] = []
        async with self.pool.acquire() as conn, conn.transaction():
            # Known dependents first: registered views over the relations
            # being dropped would otherwise fail the no-CASCADE drops below.
            # All of the namespace's registered views move; their bookkeeping
            # rows stay, and they are recreated below where they can stand.
            for reg_name in await self.drop_registered_views(namespace, conn):
                dropped.append(f"{schema}.{reg_name}")
            if entities_kind == "view":
                await conn.execute(f'DROP VIEW IF EXISTS "{schema}"."{entities_view}"')
                dropped.append(f"{schema}.{entities_view}")
            if bare_kind == "view":
                await conn.execute(f'DROP VIEW IF EXISTS "{schema}"."{base}"')
                dropped.append(f"{schema}.{base}")
            elif bare_kind == "table":
                await conn.execute(f'DROP TABLE IF EXISTS "{schema}"."{base}"')
                dropped.append(f"{schema}.{base}")
            for version in sorted(version_tables):
                table = version_tables[version]
                await conn.execute(f'DROP TABLE IF EXISTS "{schema}"."{table}"')
                dropped.append(f"{schema}.{table}")
        self._forget_ensured(namespace, base)
        # Every registered view was moved out of the way above, including
        # the ones over other templates' relations: put back what can stand
        # now. Views over the dropped relations come back once the rebuild
        # recreates them (ensure_views_for_template).
        await self.recreate_registered_views(namespace)
        if dropped:
            logger.info(
                f'Dropped {len(dropped)} relation(s) for "{schema}"."{base}": '
                f"{dropped}"
            )
        return dropped
