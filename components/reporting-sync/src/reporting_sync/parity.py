"""Reporting-layer parity check — does postgres reflect what sync should have built?

The standing per-namespace verification designed in the restore-verification
fireside: for every sync-enabled template of a namespace, verify the table
exists in the namespace's schema, its columns match what the schema manager
would build from the template (single oracle — no parallel schema
derivation), the bookkeeping row landed, and (optionally) the row count
matches the same document-store query the batch sync consumes.

Two consumers, one code path: the restore orchestrator calls it after the
documents to settle its reporting verdict, and operators/agents call it ad hoc
— the one-request answer to "why does the reporting layer look empty".

The answer is one of three verdicts (``verdict``), each with the per-surface
findings that produced it (``reasons``): ``verified`` — every check ran and
found nothing missing; ``failed`` — a check found rows or tables absent, so the
namespace needs the batch sync it names; ``unverified`` — nothing could be
settled: a store did not answer, there was nothing to check, or the
namespace's sync is still running while something is left for it to settle (a
gap the check found, rows it never counted, or a template whose rows were not
comparable — see ``counts_comparable`` below). A sync in flight over a layer
whose rows were counted and already match has nothing left to write, and does
not hold the verdict open. The counters (``structural_issues``,
``count_mismatches``, ``derived_issues``) and ``ok`` stay what they were: what
ran and whether it was clean. A verdict goes further and refuses to call a
check it could not run a clean one.

Beyond the document tables it covers everything else reporting derives for
a namespace, because a check that passes while those are empty is the
failure it exists to catch:
- each view registered in ``_wip_views`` exists in the namespace's schema
  (always checked — presence is structure);
- with counts: active ``terminologies``, ``terms`` and ``term_relations`` rows
  match def-store's active totals, every active term carrying names has
  ``term_names`` rows, and ``term_closure`` holds the reflexive rows its
  rebuild writes (one per active term per relation type in use) — so a closure
  that was never rebuilt, or is stale against its term set or the relation
  types in use, shows. A closure missing only non-reflexive edges does NOT
  show here; a failed rebuild is retried by the maintainer until it lands.
  Right after a term or relation write the closure lags by its rebuild debounce.

Honest limits, by design:
- Extra actual columns are never an issue (sync only ever adds). A template
  that extends another is checked against its resolved form, inherited
  fields included.
- Count comparison is exact only for sync_strategy latest_only (the
  default): expected = the document-store active-document total, the same
  number batch sync pages through. For all_versions the expectation is not
  derivable from one call; those templates report counts_comparable=False, and
  a namespace holding one never reads a clean check as settled — its verdict
  stays open while its sync is in flight.
"""

import logging
from typing import Any, NamedTuple

import asyncpg
import httpx
from pydantic import BaseModel, Field

from .config import settings
from .models import ReportingConfig
from .schema_manager import SchemaManager
from .url_path import seg

logger = logging.getLogger(__name__)


class TemplateParity(BaseModel):
    """Per-template parity row.

    Post-split semantics (per-version reporting tables): ``table_present``
    means the LATEST version's physical table exists — the table the next
    write against latest would land in — and ``missing_columns`` is checked
    against it. ``actual_rows`` aggregates across every version table (a
    document lives in exactly one under latest_only, so the sum is the
    entity count), leaving out rows of soft-deleted documents.
    ``expected_documents`` counts documents whose latest version is active,
    once each. Both sides count live documents. The field names and their
    pass/fail meaning are stable on purpose: the namespace verdict is computed
    from them, and operators read them directly.
    """

    template_value: str
    # The template's own namespace when another namespace owns it (a shared
    # template the checked namespace's documents use); null for its own.
    template_namespace: str | None = None
    sync_enabled: bool = True
    table_present: bool = False
    missing_columns: list[str] = Field(default_factory=list)
    bookkeeping_row: bool = False
    counts_comparable: bool = True
    expected_documents: int | None = None
    actual_rows: int | None = None
    counts_match: bool | None = None
    error: str | None = None
    # Per-version split additions
    version_tables: list[int] = Field(default_factory=list)
    view_present: bool = False
    legacy_table: bool = False

    @property
    def structural_ok(self) -> bool:
        """An owned template needs its latest version's table. A foreign
        template is checked only because the namespace has live documents on
        it; their tables are made lazily per pinned version, so it needs a
        version table, and the latest one's shape when that one exists."""
        present = self.table_present if self.template_namespace is None else bool(
            self.version_tables
        )
        return (
            present
            and not self.missing_columns
            and not self.legacy_table
            and self.error is None
        )

    @property
    def derived_ok(self) -> bool:
        """The entity view a template's tables are queried through, and its
        bookkeeping row. Not part of structural_ok, which a restore reads
        between phases."""
        return not self.version_tables or (self.view_present and self.bookkeeping_row)


class DerivedTableParity(BaseModel):
    """Parity of one fixed-schema table reporting derives from def-store.

    ``issue`` is a stable code when the table does not hold what it should:
    ``terminologies_mismatch`` / ``terms_mismatch`` / ``term_relations_mismatch``
    (active rows differ from def-store's active total), ``term_names_missing``
    (active terms with names but no name rows; ``expected_rows`` counts such
    terms and ``actual_rows`` how many have rows), ``term_closure_stale``
    (reflexive rows differ from what a rebuild writes), ``check_failed`` (the
    check itself could not run — ``error`` says why).
    """

    table: str
    expected_rows: int | None = None
    actual_rows: int | None = None
    issue: str | None = None
    error: str | None = None


class UnclaimedRows(BaseModel):
    """Live rows in a template table that no checked template counts.

    Several templates can write to one table (a shared ``reporting.table_name``,
    or the same value). Each template's row counts only its own rows, so the
    rows of a template that no longer syncs into the table (its sync was turned
    off and its rows were not deleted), or that no longer exists, would be
    counted nowhere; this names them. ``table`` is the base name the version
    tables share, ``rows`` how many live rows carry a ``template_id`` that no
    syncing template checked here counts. ``error`` says why the table could
    not be checked; ``rows`` is then null.
    """

    table: str
    rows: int | None = None
    error: str | None = None


class ViewParity(BaseModel):
    """A view registered for the namespace, and whether it exists as one."""

    view_name: str
    present: bool


# The parity verdict. Stable on the wire: a restore records these verbatim,
# so a caller can branch on them instead of reading the counters.
VERIFIED = "verified"
FAILED = "failed"
UNVERIFIED = "unverified"

# A finding whose own text says the check did not run. It can never make a
# namespace "failed" — an unchecked table is not a proven gap — so it lands in
# the unverified group instead, where a caller sees it as "could not tell".
BLOCKED_ISSUE = "check_failed"


class ParityReason(BaseModel):
    """One finding of the parity check: what is missing, or why it could not
    be told.

    ``kind`` is the surface — ``template``, ``table``, ``view`` or
    ``namespace``; ``name`` which one; ``issue`` a stable code; ``detail`` the
    same finding in one line, for a job record or a terminal;
    ``expected``/``actual`` the numbers where the check has them.
    """

    kind: str
    name: str | None = None
    issue: str
    detail: str
    expected: int | None = None
    actual: int | None = None


class NamespaceParityResult(BaseModel):
    namespace: str
    schema_name: str
    schema_present: bool
    table_count: int
    bookkeeping_tables_ok: bool = True
    bookkeeping_error: str | None = None
    templates: list[TemplateParity] = Field(default_factory=list)
    templates_skipped_sync_disabled: int = 0
    structural_issues: int = 0
    count_mismatches: int = 0
    derived_tables: list[DerivedTableParity] = Field(default_factory=list)
    views: list[ViewParity] = Field(default_factory=list)
    # Template tables holding live rows that no checked template counts
    # (counted with include_counts only).
    unclaimed_rows: list[UnclaimedRows] = Field(default_factory=list)
    # Failing derived tables plus missing registered views. Kept apart from
    # structural_issues because the term data and the views land after the
    # document tables.
    derived_issues: int = 0
    ok: bool = False
    # Whether row counts were compared at all. The structure-only form
    # (include_counts=false) never looks at rows, and a caller must be able to
    # see that on the answer: a "verified" there covers tables and columns, not
    # the documents that should be in them.
    counts_included: bool = True
    # verified | failed | unverified — see VERIFIED/FAILED/UNVERIFIED. The one
    # answer a caller branches on; reasons carries what stands behind it.
    verdict: str = UNVERIFIED
    reasons: list[ParityReason] = Field(default_factory=list)


async def _fetch_namespace_templates(namespace: str) -> list[dict[str, Any]]:
    """All ACTIVE templates of a namespace, latest version each — the
    structural contract: the latest-active version is the one a new write
    lands on, so its table is what must exist.

    Deliberately NOT the same listing the batch sync iterates: the batch
    sync's instance-wide list is status-free (a fully-deactivated
    template's documents must still sync), and its eager table-ensure is
    active-aware to match THIS listing. A template whose every version is
    inactive is absent here and exempt from the structural gate — its
    documents' tables materialize lazily at sync time."""
    templates: list[dict[str, Any]] = []
    page = 1
    async with httpx.AsyncClient() as client:
        while True:
            response = await client.get(
                f"{settings.template_store_url}/api/template-store/templates",
                params={
                    "namespace": namespace,
                    "status": "active",
                    "latest_only": "true",
                    "page": page,
                    "page_size": 100,
                },
                headers={"X-API-Key": settings.api_key},
                timeout=30.0,
            )
            response.raise_for_status()
            data = response.json()
            items = data.get("items", [])
            for item in items:
                # The listing serves templates as stored; one that extends
                # another is re-read resolved, the shape its tables are built
                # from (inherited fields included).
                if item.get("extends"):
                    resolved = await client.get(
                        f"{settings.template_store_url}/api/template-store/templates/"
                        f"{seg(str(item['template_id']))}",
                        params={"version": str(item.get("version", 1))},
                        headers={"X-API-Key": settings.api_key},
                        timeout=30.0,
                    )
                    resolved.raise_for_status()
                    item = resolved.json()
                templates.append(item)
            if len(items) < 100:
                return templates
            page += 1


def _store_failure(store: str, e: httpx.HTTPError) -> str:
    """Why a store read failed: a 4xx is the store refusing the read, which a
    retry will not change; anything else is the store not answering."""
    if isinstance(e, httpx.HTTPStatusError) and 400 <= e.response.status_code < 500:
        return f"{store} refused the read (HTTP {e.response.status_code})"
    return f"{store} unavailable: {e}"


def _base_table(template: dict[str, Any]) -> str:
    """The base relation a template's documents land in, by
    SchemaManager.get_table_name's rule: its reporting.table_name when set,
    otherwise doc_<value> lowered."""
    override = (template.get("reporting") or {}).get("table_name")
    return str(override) if override else f"doc_{str(template.get('value', '')).lower()}"


def _syncs(template: dict[str, Any]) -> bool:
    """Whether the template's documents reach reporting at all.

    A template that does not sync writes no rows: its documents belong in no
    expected count, and it must not hold a table behind which a syncing
    template's documents go unchecked."""
    return ReportingConfig(**(template.get("reporting") or {})).syncs


async def _fetch_foreign_templates(
    namespace: str, owned: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[TemplateParity]]:
    """The templates of OTHER namespaces the namespace's live documents use,
    and a row with an error for each one that could not be read.

    Reporting tables live in the document's namespace schema, so a shared
    template materialises tables here too; the owned listing cannot see it.
    Document Store's template facets name them (live documents, each
    template's own namespace). Each is read at its latest version, resolved,
    and grouped by the table it writes to (_base_table) — but only the
    templates whose documents reach reporting (_syncs) are grouped: a
    template that does not sync is a row of its own, which the caller counts
    as skipped. Two syncing templates writing to the same table are one row:
    the first carries ``_count_template_ids`` for every template sharing that
    table, and the count covers the documents of all of them. One writing to
    an owned template's table is no row of its own: the owned template
    defines the table, and its row's count covers the foreign documents too
    (the owned dict gains ``_count_template_ids``). A template that cannot be
    read is a row with the reason; its documents are counted under
    doc_<its value> — the table it writes to unless it names another — when a
    template that syncs holds that table. A facet listing that fails raises
    (the caller reports the sweep as not done)."""
    owned_ids = {t.get("template_id") for t in owned}
    async with httpx.AsyncClient() as client:
        response = await client.get(
            f"{settings.document_store_url}/api/document-store/documents/template-facets",
            params={"namespace": namespace, "status": "active"},
            headers={"X-API-Key": settings.api_key},
            timeout=30.0,
        )
        response.raise_for_status()
        facets = [
            f for f in response.json().get("facets", [])
            if f.get("template_id") not in owned_ids and f.get("document_count")
        ]
        failed: list[TemplateParity] = []
        rows = await _group_by_table(
            client, facets,
            {_base_table(t): t for t in owned if _syncs(t)}, failed,
        )
    return rows, failed


def _count_under(holder: dict[str, Any], template_id: str) -> None:
    """Count ``template_id``'s documents in ``holder``'s row: they land in its
    tables. An owned template starts from its own id."""
    ids = holder.setdefault(
        "_count_template_ids", [holder.get("id") or holder.get("template_id")],
    )
    ids.append(template_id)


def _group_one(
    item: dict[str, Any], template_id: str,
    owned_by_table: dict[str, dict[str, Any]], by_table: dict[str, dict[str, Any]],
) -> None:
    """Put a read template's documents where they land: the row of the
    template already holding its table, or a new row for that table."""
    table = _base_table(item)
    holder = owned_by_table.get(table) or by_table.get(table)
    if holder is None:
        by_table[table] = item
    else:
        _count_under(holder, template_id)


async def _group_by_table(
    client: httpx.AsyncClient, facets: list[dict[str, Any]],
    owned_by_table: dict[str, dict[str, Any]], failed: list[TemplateParity],
) -> list[dict[str, Any]]:
    """One row per table the facets' syncing templates write to, and one row
    each for the ones that do not sync. The first syncing read carries
    ``_count_template_ids`` for every syncing template sharing that table, the
    unreadable ones counted under doc_<their value>. A template writing to an
    owned table is not a row of its own: the owned row counts its documents.

    ``owned_by_table`` holds only the owned templates that sync, so a
    non-syncing template neither takes documents into a count nor holds a
    table behind which a syncing template's documents go unchecked. A
    non-syncing template is still a row of its own, so the caller counts it as
    skipped rather than folding it into a count it cannot contribute to."""
    by_table: dict[str, dict[str, Any]] = {}
    unsynced: list[dict[str, Any]] = []
    unread: list[tuple[str, str]] = []
    for facet in facets:
        item = await _read_foreign_template(client, facet, failed)
        if item is None:
            value = str(facet.get("template_value") or "").lower()
            if value:
                unread.append((f"doc_{value}", facet["template_id"]))
            continue
        if _syncs(item):
            _group_one(item, facet["template_id"], owned_by_table, by_table)
        else:
            unsynced.append(item)
    for table, template_id in unread:
        holder = owned_by_table.get(table) or by_table.get(table)
        if holder is not None:
            _count_under(holder, template_id)
    return [*by_table.values(), *unsynced]


async def _read_foreign_template(
    client: httpx.AsyncClient, facet: dict[str, Any], failed: list[TemplateParity],
) -> dict[str, Any] | None:
    """The facet's template at its latest version, or None with a row in
    ``failed`` saying why it could not be read."""
    try:
        template = await client.get(
            f"{settings.template_store_url}/api/template-store/templates/"
            f"{seg(str(facet['template_id']))}",
            headers={"X-API-Key": settings.api_key},
            timeout=30.0,
        )
        template.raise_for_status()
    except httpx.HTTPError as e:
        gone = isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 404
        failed.append(TemplateParity(
            template_value=str(facet.get("template_value") or facet["template_id"]),
            template_namespace=facet.get("template_namespace"),
            error=(
                f"template {facet['template_id']} not found, though live documents use it"
                if gone else _store_failure("template-store", e)
            ),
        ))
        return None
    item: dict[str, Any] = template.json()
    item["_foreign_namespace"] = item.get("namespace") or facet.get("template_namespace")
    item["_count_template_ids"] = [facet["template_id"]]
    return item


async def _expected_document_total(template_id: str, namespace: str) -> int:
    """How many of the namespace's documents of the template are live: those
    whose LATEST version is active, one per document.

    That is what a latest_only reporting table holds a live row for. Counting
    active version rows instead would count a document twice when several of
    its versions are active (a merge with older_versions=keep leaves that),
    and the comparison would fail on correct data.

    Only the namespace's own documents: a document lives in its own
    namespace's reporting schema, so documents another namespace created on
    this template are never rows here, and counting them would report a gap
    no sync can close.
    """
    async with httpx.AsyncClient() as client:
        response = await client.get(
            f"{settings.document_store_url}/api/document-store/documents",
            params={"template_id": template_id, "namespace": namespace,
                    "status": "active", "latest_only": "true",
                    "page": 1, "page_size": 1},
            headers={"X-API-Key": settings.api_key},
            timeout=30.0,
        )
        response.raise_for_status()
        return int(response.json().get("total", 0))


async def _expected_active_terminologies(namespace: str) -> int:
    """How many active terminologies def-store holds for the namespace — the
    listing the terminology batch sync pages through."""
    async with httpx.AsyncClient() as client:
        response = await client.get(
            f"{settings.def_store_url}/api/def-store/terminologies",
            params={"namespace": namespace, "status": "active",
                    "page": 1, "page_size": 1},
            headers={"X-API-Key": settings.api_key},
            timeout=30.0,
        )
        response.raise_for_status()
        return int(response.json().get("total", 0))


async def _expected_active_terms(namespace: str) -> int:
    """How many active terms def-store holds for the namespace.

    Summed per terminology over the same terminology listing the term batch
    sync walks, asking each for its active total. The terminology's own
    term_count is not used: it is a denormalized counter, and this check
    must not trust a second copy.
    """
    total = 0
    async with httpx.AsyncClient() as client:
        page = 1
        terminology_ids: list[str] = []
        while True:
            response = await client.get(
                f"{settings.def_store_url}/api/def-store/terminologies",
                params={"namespace": namespace, "page": page, "page_size": 100},
                headers={"X-API-Key": settings.api_key},
                timeout=30.0,
            )
            response.raise_for_status()
            data = response.json()
            terminology_ids.extend(t["terminology_id"] for t in data.get("items", []))
            if page >= data.get("pages", 1):
                break
            page += 1
        for tid in terminology_ids:
            response = await client.get(
                f"{settings.def_store_url}/api/def-store/terminologies/{seg(tid)}/terms",
                params={"namespace": namespace, "status": "active",
                        "page": 1, "page_size": 1},
                headers={"X-API-Key": settings.api_key},
                timeout=30.0,
            )
            response.raise_for_status()
            total += int(response.json().get("total", 0))
    return total


async def _expected_active_relations(namespace: str) -> int:
    """How many active term relations def-store holds for the namespace —
    the listing the relation batch sync pages through."""
    async with httpx.AsyncClient() as client:
        response = await client.get(
            f"{settings.def_store_url}/api/def-store/ontology/term-relations/all",
            params={"namespace": namespace, "status": "active",
                    "page": 1, "page_size": 1},
            headers={"X-API-Key": settings.api_key},
            timeout=30.0,
        )
        response.raise_for_status()
        return int(response.json().get("total", 0))


async def _count_active(conn: asyncpg.Connection, schema: str, table: str, namespace: str) -> int:
    """Active rows of a namespace in one of its fixed-schema tables; 0 when
    the table was never created (nothing synced yet)."""
    if not await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", f'"{schema}"."{table}"'):
        return 0
    return int(await conn.fetchval(
        f'SELECT count(*) FROM "{schema}"."{table}" '  # nosec B608  # schema from _safe_ident, table a code constant, values bound
        "WHERE namespace = $1 AND status = 'active'",
        namespace,
    ) or 0)


async def _term_names_parity(conn: asyncpg.Connection, schema: str, namespace: str) -> DerivedTableParity:
    """Every active term that carries names must have its name rows.

    ``terms.aliases`` holds every name's value, written in the same sync
    step as the term's ``term_names`` rows, so a term with aliases and no
    name rows is a sync that stopped half way."""
    row = DerivedTableParity(table="term_names", expected_rows=0, actual_rows=0)
    if not await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", f'"{schema}"."terms"'):
        return row
    has_names = await conn.fetchval(
        "SELECT to_regclass($1) IS NOT NULL", f'"{schema}"."term_names"'
    )
    with_rows = (
        f"""count(*) FILTER (WHERE EXISTS (
               SELECT 1 FROM "{schema}"."term_names" n
               WHERE n.namespace = t.namespace AND n.term_id = t.term_id))"""  # nosec B608  # schema from _safe_ident
        if has_names else "0"
    )
    counts = await conn.fetchrow(
        f"""
        SELECT count(*) AS named, {with_rows} AS with_rows
        FROM "{schema}"."terms" t
        WHERE t.namespace = $1 AND t.status = 'active'
          AND jsonb_array_length(coalesce(t.aliases, '[]'::jsonb)) > 0
        """,  # nosec B608  # schema from _safe_ident, values bound
        namespace,
    )
    row.expected_rows, row.actual_rows = int(counts["named"]), int(counts["with_rows"])
    if row.expected_rows != row.actual_rows:
        row.issue = "term_names_missing"
    return row


async def _term_closure_parity(conn: asyncpg.Connection, schema: str, namespace: str) -> DerivedTableParity:
    """The closure must hold the reflexive rows its rebuild writes: one per
    active term per relation type in use (active relations, plus is_a when
    an active term has a parent). A closure that was never rebuilt, or
    predates terms or relation types added since, holds a different number.
    """
    row = DerivedTableParity(table="term_closure")
    has = {
        t: await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", f'"{schema}"."{t}"')
        for t in ("terms", "term_relations", "term_closure")
    }
    if not has["terms"]:
        expected = 0
    else:
        relation_types = (
            f'SELECT relation_type FROM "{schema}"."term_relations" '  # nosec B608  # schema from _safe_ident, values bound
            "WHERE namespace = $1 AND status = 'active' UNION "
            if has["term_relations"] else ""
        )
        expected = int(await conn.fetchval(
            f"""
            SELECT (SELECT count(*) FROM "{schema}"."terms"
                    WHERE namespace = $1 AND status = 'active')
                 * (SELECT count(*) FROM (
                        {relation_types}
                        SELECT 'is_a' FROM "{schema}"."terms"
                        WHERE namespace = $1 AND status = 'active'
                          AND parent_term_id IS NOT NULL
                    ) types)
            """,  # nosec B608  # schema from _safe_ident, values bound
            namespace,
        ) or 0)
    actual = 0
    if has["term_closure"]:
        actual = int(await conn.fetchval(
            f'SELECT count(*) FROM "{schema}"."term_closure" '  # nosec B608  # schema from _safe_ident, values bound
            "WHERE namespace = $1 AND depth = 0",
            namespace,
        ) or 0)
    row.expected_rows, row.actual_rows = expected, actual
    if expected != actual:
        row.issue = "term_closure_stale"
    return row


async def _registered_views_parity(
    sm: SchemaManager, schema: str, namespace: str
) -> list[ViewParity]:
    try:
        names = [n for n, _ in await sm.registered_views(namespace)]
    except asyncpg.UndefinedTableError:
        return []  # no bookkeeping table yet: nothing was ever registered
    return [
        ViewParity(view_name=name, present=await sm.relation_kind(schema, name) == "view")
        for name in names
    ]


async def _derived_table_parity(
    pool: asyncpg.Pool, schema: str, namespace: str
) -> list[DerivedTableParity]:
    """The terminology and term tables, each checked independently: one
    failing check must not hide the others."""
    rows: list[DerivedTableParity] = []

    for table, expected_fn, issue in (
        ("terminologies", _expected_active_terminologies, "terminologies_mismatch"),
        ("terms", _expected_active_terms, "terms_mismatch"),
        ("term_relations", _expected_active_relations, "term_relations_mismatch"),
    ):
        row = DerivedTableParity(table=table)
        try:
            row.expected_rows = await expected_fn(namespace)
            async with pool.acquire() as conn:
                row.actual_rows = await _count_active(conn, schema, table, namespace)
            if row.expected_rows != row.actual_rows:
                row.issue = issue
        except Exception as e:  # def-store down or postgres error: say so, keep going
            row.issue, row.error = "check_failed", str(e)
            logger.warning(f"Parity check of {namespace}/{table} failed: {e}")
        rows.append(row)

    for table, check in (
        ("term_names", _term_names_parity),
        ("term_closure", _term_closure_parity),
    ):
        try:
            async with pool.acquire() as conn:
                rows.append(await check(conn, schema, namespace))
        except Exception as e:
            rows.append(DerivedTableParity(table=table, issue="check_failed", error=str(e)))
            logger.warning(f"Parity check of {namespace}/{table} failed: {e}")
    return rows


class _Sweep(NamedTuple):
    """What the template listing reached: the templates to check, and why the
    shared ones were not.

    ``templates`` is None when the namespace's own listing failed — nothing
    could be checked. ``shared_sweep_error`` names why the shared-template
    sweep did not run while the namespace's own templates still were: a
    sweep that did not run is a check that could not run, never an answer of
    "this namespace uses no shared templates"."""

    templates: list[dict[str, Any]] | None
    shared_sweep_error: str | None = None


async def _templates_to_check(
    namespace: str, result: NamespaceParityResult,
) -> _Sweep:
    """The namespace's own templates and the shared ones its documents use;
    no templates when its own cannot be listed (recorded on ``result``).

    The shared templates' sweep can fail on its own: the namespace's own
    templates are still checked, and the failure is reported on ``result`` and
    in the sweep, never read as "no shared templates". A shared template that
    cannot be read is a row with the reason."""
    try:
        templates = await _fetch_namespace_templates(namespace)
    except httpx.HTTPError as e:
        result.bookkeeping_error = (result.bookkeeping_error or "") + (
            f" {_store_failure('template-store', e)}"
        )
        return _Sweep(None)
    try:
        foreign, unreadable = await _fetch_foreign_templates(namespace, templates)
    except httpx.HTTPError as e:
        why = _store_failure("document-store", e)
        result.bookkeeping_error = (result.bookkeeping_error or "") + (
            f" shared templates not checked ({why})"
        )
        return _Sweep(templates, shared_sweep_error=why)
    result.templates.extend(unreadable)
    result.structural_issues += len(unreadable)
    return _Sweep(templates + foreign)


async def check_namespace_parity(
    pool: asyncpg.Pool,
    namespace: str,
    include_counts: bool = True,
    *,
    sync_running: bool = False,
) -> NamespaceParityResult:
    """Run the parity check for one namespace and settle its verdict.

    ``sync_running`` — the namespace's batch sync is still in flight — comes
    from the service that runs it, so the check can say "still syncing" itself
    instead of letting a row the sync has not written yet read as a gap.
    """
    sm = SchemaManager(pool)
    schema = sm.schema_for(namespace)
    result = await _schema_presence(pool, namespace, schema)
    result.counts_included = include_counts
    await _check_bookkeeping(pool, namespace, result)

    sweep = await _templates_to_check(namespace, result)
    if sweep.templates is None:
        result.ok = False
        return _set_verdict(
            result, sync_running=sync_running, templates_unreadable=True,
        )

    claimed: dict[str, tuple[dict[str, Any], ReportingConfig, set[str]]] = {}
    for template in sweep.templates:
        config = ReportingConfig(**(template.get("reporting") or {}))
        if not config.syncs:
            result.templates_skipped_sync_disabled += 1
            continue
        _claim(claimed, template, config)
        row = await _template_parity(
            pool, sm, schema, namespace, template, config,
            include_counts=include_counts,
            bookkeeping_ok=result.bookkeeping_tables_ok,
        )
        if not row.structural_ok:
            result.structural_issues += 1
        if row.counts_match is False:
            result.count_mismatches += 1
        result.templates.append(row)

    if include_counts:
        await _unclaimed_rows(pool, sm, schema, namespace, claimed, result)
    await _derived_parity(pool, sm, schema, namespace, result, include_counts=include_counts)
    result.derived_issues += sum(1 for t in result.templates if not t.derived_ok)
    result.ok = _all_clear(result)
    return _set_verdict(
        result, sync_running=sync_running, shared_sweep_error=sweep.shared_sweep_error,
        counts_checked=include_counts,
    )


def _set_verdict(
    result: NamespaceParityResult,
    *,
    sync_running: bool,
    templates_unreadable: bool = False,
    shared_sweep_error: str | None = None,
    counts_checked: bool = False,
) -> NamespaceParityResult:
    """The one verdict, with every finding that stands behind it.

    ``failed`` only when a check PROVED something missing, and only once the
    check can be trusted: a namespace whose sync has not landed, whose template
    list could not be read, whose shared templates were never swept, or whose
    bookkeeping is unusable is ``unverified`` — a gap seen mid-sync is
    provisional, and one read through unusable bookkeeping proves nothing. A
    check that could not run is ``unverified`` too, and so is a namespace with
    nothing to check: a caller must never read "nobody looked" as clean. Under
    whatever verdict, every finding is listed, so none is hidden by its
    neighbour.

    A running sync holds the verdict open only while the check found
    something it could still change. When the counts were checked, every
    surface they cover was comparable, and every table, row count, term table
    and view already matches, the layer is complete now: a sync still in flight
    can only write what is there already, so it does not make a clean namespace
    unverified (a merge into a namespace already at parity triggers exactly
    that sync). A surface the check could not compare does not settle anything:
    an all_versions template's rows were never counted against its documents, so
    the sync in flight may still have the whole table to rewrite.
    """
    proven, blocked = _findings(result)
    settled = counts_checked and not proven and not blocked and _counts_comparable(result)
    blockers = _blockers(
        result, sync_running and not settled, templates_unreadable, shared_sweep_error,
    )
    if blockers:
        result.verdict, result.reasons = UNVERIFIED, blockers + proven + blocked
    elif proven:
        result.verdict, result.reasons = FAILED, proven + blocked
    elif blocked:
        result.verdict, result.reasons = UNVERIFIED, blocked
    else:
        result.verdict, result.reasons = VERIFIED, []
    return result


def _findings(result: NamespaceParityResult) -> tuple[list[ParityReason], list[ParityReason]]:
    """Every per-surface finding of the check: what it proved missing, and
    what it could not run to find out."""
    seen = (
        _template_findings_of(result) + _unclaimed_findings(result)
        + _derived_findings(result) + _view_findings(result)
    )
    blocked = [r for r in seen if r.issue == BLOCKED_ISSUE]
    proven = [r for r in seen if r.issue != BLOCKED_ISSUE]
    return proven, blocked


def _counts_comparable(result: NamespaceParityResult) -> bool:
    """Whether the count comparison could look at every template it covers.

    An ``all_versions`` template's expected row count is not derivable from one
    query (see _template_counts), so its rows were never compared against its
    documents. An all-clear that skipped a surface proves nothing about what the
    sync still has to write there, and cannot be the evidence that lets a
    running sync read as settled."""
    return all(row.counts_comparable for row in result.templates)


def _template_findings_of(result: NamespaceParityResult) -> list[ParityReason]:
    """The findings of every template row; the bookkeeping only counts as a
    source of truth when the check said it is one."""
    return [
        r for row in result.templates
        for r in _template_findings(row, bookkeeping_ok=result.bookkeeping_tables_ok)
    ]


def _unclaimed_findings(result: NamespaceParityResult) -> list[ParityReason]:
    """A finding for each template table holding rows no checked template
    counts, or that could not be checked for them."""
    return [
        ParityReason(
            kind="table", name=u.table, issue=BLOCKED_ISSUE,
            detail=f"{u.table}: could not be checked for unclaimed rows — {u.error}",
        )
        if u.error else ParityReason(
            kind="table", name=u.table, issue="unclaimed_rows", expected=0, actual=u.rows,
            detail=(
                f"{u.table}: {u.rows} live rows belong to no template that syncs "
                "into it — rows of a template whose sync is off, or that no longer "
                "exists"
            ),
        )
        for u in result.unclaimed_rows
    ]


def _derived_findings(result: NamespaceParityResult) -> list[ParityReason]:
    """The findings of the terminology and term tables, skipping the ones that
    matched."""
    return [r for r in (_derived_finding(d) for d in result.derived_tables) if r]


def _view_findings(result: NamespaceParityResult) -> list[ParityReason]:
    """The findings of the views registered for the namespace."""
    return [r for r in (_view_finding(v) for v in result.views) if r]


def _blockers(
    result: NamespaceParityResult,
    sync_running: bool,
    templates_unreadable: bool,
    shared_sweep_error: str | None = None,
) -> list[ParityReason]:
    """Why no verdict is possible here: a store did not answer, the sync has
    not landed, or there was nothing to check."""
    blockers: list[ParityReason] = []
    if templates_unreadable:
        blockers.append(ParityReason(
            kind="namespace", name=result.namespace, issue="templates_unreadable",
            detail=(
                f"the namespace's templates could not be listed"
                f"{result.bookkeeping_error or ' — the template store did not answer'}"
                ", so none of its tables were checked"
            ),
        ))
    if shared_sweep_error:
        # The namespace's own tables were checked and look fine; what is
        # unknown is the shared templates its documents use, whose tables live
        # in this schema and were never looked at.
        blockers.append(ParityReason(
            kind="namespace", name=result.namespace, issue="shared_templates_unchecked",
            detail=(
                "the shared templates its documents use could not be listed "
                f"({shared_sweep_error}), so their tables "
                "in this namespace were not checked"
            ),
        ))
    if not result.bookkeeping_tables_ok:
        blockers.append(ParityReason(
            kind="namespace", name=result.namespace, issue="bookkeeping_unusable",
            detail=result.bookkeeping_error or "the reporting bookkeeping tables are unusable",
        ))
    if sync_running:
        blockers.append(ParityReason(
            kind="namespace", name=result.namespace, issue="sync_running",
            detail=(
                f"namespace '{result.namespace}' has a batch sync still running"
            ),
        ))
    if not blockers and not _checked_anything(result):
        blockers.append(ParityReason(
            kind="namespace", name=result.namespace, issue="nothing_checked",
            detail=(
                "no sync-enabled template, registered view or term data to check "
                f"in namespace '{result.namespace}'"
            ),
        ))
    return blockers


def _checked_anything(result: NamespaceParityResult) -> bool:
    """Whether the check had any surface to look at at all."""
    return (
        bool(result.templates)
        or bool(result.views)
        or any(d.expected_rows for d in result.derived_tables)
    )


def _template_owner(row: TemplateParity) -> str:
    """A template row named for the operator: qualified when another
    namespace owns the template, since its tables are still this namespace's."""
    return f"{row.template_namespace}:{row.template_value}" if row.template_namespace \
        else row.template_value


def _template_findings(row: TemplateParity, *, bookkeeping_ok: bool) -> list[ParityReason]:
    """What a template row says about its tables: the table, its shape, its
    rows, and the entity view and bookkeeping row the split layout needs —
    or why the check of it could not run. Mirrors structural_ok/derived_ok,
    which decide whether there is anything to explain.
    """
    owner = _template_owner(row)
    if row.error:
        return [ParityReason(
            kind="template", name=row.template_value, issue=BLOCKED_ISSUE,
            detail=f"{owner}: could not be checked — {row.error}",
        )]
    findings: list[ParityReason] = []
    # A foreign template's tables are made per pinned version as its
    # documents arrive, so for one it is enough that a version table exists
    # (structural_ok states the same rule).
    present = bool(row.version_tables) if row.template_namespace else row.table_present
    if not present:
        findings.append(ParityReason(
            kind="template", name=row.template_value, issue="table_missing",
            detail=f"{owner}: no reporting table in the namespace's schema",
        ))
    elif row.missing_columns:
        findings.append(ParityReason(
            kind="template", name=row.template_value, issue="columns_missing",
            detail=f"{owner}: table is missing columns {row.missing_columns}",
        ))
    if row.legacy_table:
        findings.append(ParityReason(
            kind="template", name=row.template_value, issue="legacy_table",
            detail=(
                f"{owner}: a pre-split table still holds its bare name, shadowing "
                "the entity view — drop it, then re-run the batch sync"
            ),
        ))
    if row.counts_match is False:
        findings.append(ParityReason(
            kind="template", name=row.template_value, issue="count_mismatch",
            expected=row.expected_documents, actual=row.actual_rows,
            detail=(
                f"{owner}: {row.actual_rows} of {row.expected_documents} "
                "live documents have rows"
            ),
        ))
    findings.extend(_template_derived_findings(row, owner=owner, bookkeeping_ok=bookkeeping_ok))
    return findings


def _template_derived_findings(
    row: TemplateParity, *, owner: str, bookkeeping_ok: bool,
) -> list[ParityReason]:
    """The two things a versioned template's tables are queried through: its
    entity view and its migration row. Only meaningful once a version table
    exists, and the row only once the bookkeeping itself is usable."""
    if not row.version_tables:
        return []
    findings: list[ParityReason] = []
    if not row.view_present:
        findings.append(ParityReason(
            kind="template", name=row.template_value, issue="entity_view_missing",
            detail=f"{owner}: its entity view is missing — re-run the batch sync",
        ))
    if bookkeeping_ok and not row.bookkeeping_row:
        findings.append(ParityReason(
            kind="template", name=row.template_value, issue="bookkeeping_row_missing",
            detail=(
                f"{owner}: no migration row recorded for it — re-run the batch sync"
            ),
        ))
    return findings


def _derived_finding(row: DerivedTableParity) -> ParityReason | None:
    """A term table that does not hold what def-store has, or whose check
    could not run."""
    if not row.issue:
        return None
    if row.issue == BLOCKED_ISSUE:
        return ParityReason(
            kind="table", name=row.table, issue=BLOCKED_ISSUE,
            detail=f"{row.table}: could not be checked — {row.error or 'the check did not run'}",
        )
    return ParityReason(
        kind="table", name=row.table, issue=row.issue,
        expected=row.expected_rows, actual=row.actual_rows,
        detail=f"{row.table}: {row.actual_rows} rows where {row.expected_rows} are expected",
    )


def _view_finding(view: ViewParity) -> ParityReason | None:
    """A view registered for the namespace that no longer exists."""
    if view.present:
        return None
    return ParityReason(
        kind="view", name=view.view_name, issue="view_missing",
        detail=f"registered view '{view.view_name}' is gone — re-register it",
    )


def _all_clear(result: NamespaceParityResult) -> bool:
    """Usable bookkeeping, and no structural, count or derived issue; and
    the namespace's schema present wherever anything is expected in it."""
    expects_schema = bool(result.templates) or bool(result.views)
    return (
        result.bookkeeping_tables_ok
        and result.bookkeeping_error is None
        and (result.schema_present or not expects_schema)
        and result.structural_issues == 0
        and result.count_mismatches == 0
        and result.derived_issues == 0
        and not result.unclaimed_rows
    )


async def _derived_parity(
    pool: asyncpg.Pool,
    sm: SchemaManager,
    schema: str,
    namespace: str,
    result: NamespaceParityResult,
    *,
    include_counts: bool,
) -> None:
    """The registered views and, with counts, the derived tables; and how
    many of them have an issue."""
    result.views = await _registered_views_parity(sm, schema, namespace)
    if include_counts:
        result.derived_tables = await _derived_table_parity(pool, schema, namespace)
    result.derived_issues = (
        sum(1 for t in result.derived_tables if t.issue)
        + sum(1 for v in result.views if not v.present)
    )


async def _schema_presence(
    pool: asyncpg.Pool, namespace: str, schema: str,
) -> NamespaceParityResult:
    """The namespace's result, started with whether its schema exists and
    how many tables it holds."""
    async with pool.acquire() as conn:
        schema_present = bool(await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM information_schema.schemata "
            "WHERE schema_name = $1)", schema,
        ))
        table_count = int(await conn.fetchval(
            "SELECT count(*) FROM pg_tables WHERE schemaname = $1", schema,
        ) or 0)
    return NamespaceParityResult(
        namespace=namespace,
        schema_name=schema,
        schema_present=schema_present,
        table_count=table_count,
    )


async def _check_bookkeeping(
    pool: asyncpg.Pool, namespace: str, result: NamespaceParityResult,
) -> None:
    """Whether the bookkeeping tables are namespace-keyed.

    They must be for any of the per-template rows to be meaningful. A
    database whose tables predate the namespace re-keying fails HERE,
    loudly, with remediation — instead of every doc-type sync failing one by
    one. No bookkeeping table at all is a genuinely fresh database;
    init_postgres_schema creates it at service startup.
    """
    async with pool.acquire() as conn:
        try:
            await conn.fetchval(
                "SELECT count(*) FROM public._wip_schema_migrations WHERE namespace = $1",
                namespace,
            )
        except asyncpg.UndefinedColumnError:
            result.bookkeeping_tables_ok = False
            result.bookkeeping_error = (
                "_wip_schema_migrations predates namespace keying (no "
                "namespace column) — doc-type sync cannot record migrations. "
                "Remediate by wiping the reporting database (restore ritual) "
                "or applying the namespace-column ALTER."
            )
        except asyncpg.UndefinedTableError:
            pass


def _counted_ids(template: dict[str, Any]) -> list[str]:
    """The templates a row counts: its own, plus the shared ones
    _group_by_table folded into it. Rows and documents are counted for the
    same templates."""
    return [str(t) for t in template.get("_count_template_ids") or [
        template.get("id") or template.get("template_id") or template.get("value", "")
    ]]


def _claim(
    claimed: dict[str, tuple[dict[str, Any], ReportingConfig, set[str]]],
    template: dict[str, Any], config: ReportingConfig,
) -> None:
    """Record the templates a syncing row counts under the table it writes to."""
    entry = claimed.setdefault(_base_table(template), (template, config, set()))
    entry[2].update(_counted_ids(template))


async def _unclaimed_rows(
    pool: asyncpg.Pool,
    sm: SchemaManager,
    schema: str,
    namespace: str,
    claimed: dict[str, tuple[dict[str, Any], ReportingConfig, set[str]]],
    result: NamespaceParityResult,
) -> None:
    """Name each template table holding live rows that none of the syncing
    templates writing to it counts, and each one this check could not read."""
    for table, (template, config, ids) in claimed.items():
        try:
            version_tables = await sm.list_version_tables(
                namespace, str(template.get("value", "")), config,
            )
            rows = 0
            async with pool.acquire() as conn:
                for vt in version_tables.values():
                    rows += int(await conn.fetchval(
                        f'SELECT count(*) FROM "{schema}"."{vt}" '  # nosec B608  # identifiers from list_version_tables, values bound
                        "WHERE status <> 'deleted' AND NOT (template_id = ANY($1::text[]))",
                        sorted(ids),
                    ) or 0)
        except Exception as e:
            logger.warning(f"Unclaimed-row check failed for {namespace}/{table}: {e}")
            result.unclaimed_rows.append(UnclaimedRows(table=table, error=str(e)))
            continue
        if rows:
            result.unclaimed_rows.append(UnclaimedRows(table=table, rows=rows))


async def _template_parity(
    pool: asyncpg.Pool,
    sm: SchemaManager,
    schema: str,
    namespace: str,
    template: dict[str, Any],
    config: ReportingConfig,
    *,
    include_counts: bool,
    bookkeeping_ok: bool,
) -> TemplateParity:
    """One template's row. A failure is recorded on the row: one bad
    template must not hide the rest."""
    template_value = template.get("value", "")
    row = TemplateParity(
        template_value=template_value,
        template_namespace=template.get("_foreign_namespace"),
    )
    try:
        version_tables = await _template_structure(sm, row, schema, namespace, template, config)
        if bookkeeping_ok:
            async with pool.acquire() as conn:
                row.bookkeeping_row = bool(await conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM public._wip_schema_migrations "
                    "WHERE namespace = $1 AND template_value = $2)",
                    namespace, template_value,
                ))
        if include_counts and (row.table_present or row.version_tables):
            await _template_counts(pool, row, schema, namespace, template, config, version_tables)
    except Exception as e:
        row.error = str(e)
        logger.warning(f"Parity check failed for {namespace}/{template_value}: {e}")
    return row


async def _template_structure(
    sm: SchemaManager,
    row: TemplateParity,
    schema: str,
    namespace: str,
    template: dict[str, Any],
    config: ReportingConfig,
) -> dict[int, str]:
    """Fill the row's structural findings; the template's version tables.

    The latest version's table is what the next write against latest lands
    in — its presence and shape are the structural gate. Older version
    tables are listed; their columns were shaped by their own version's
    fields at creation time.
    """
    template_value = row.template_value
    fields = SchemaManager.parse_template_fields(template.get("fields", []))
    usage = template.get("usage", "entity")
    latest_version = int(template.get("version", 1))
    table_name = sm.get_table_name(template_value, config, latest_version)
    base_name = sm.get_table_name(template_value, config)

    row.table_present = await sm.table_exists(schema, table_name)
    if row.table_present:
        existing = await sm.get_existing_columns(schema, table_name)
        expected = sm.expected_columns_for_template(fields, config, usage=usage)
        row.missing_columns = sorted(expected - existing)

    version_tables = await sm.list_version_tables(namespace, template_value, config)
    row.version_tables = sorted(version_tables)
    bare_kind = await sm.relation_kind(schema, base_name)
    row.view_present = bare_kind == "view"
    row.legacy_table = bare_kind == "table"
    return version_tables


async def _template_counts(
    pool: asyncpg.Pool,
    row: TemplateParity,
    schema: str,
    namespace: str,
    template: dict[str, Any],
    config: ReportingConfig,
    version_tables: dict[int, str],
) -> None:
    """Compare the template's live documents with its rows.

    Not comparable under all_versions. Under latest_only a document lives in
    exactly one version table — the entity count is the sum across them. A
    soft-deleted document keeps its row with status 'deleted'; it is not
    live, so it is not counted. Only the rows of the templates the row counts
    are counted: another template can write to the same tables, and its rows
    are its own row's.
    """
    strategy = str(getattr(config, "sync_strategy", "latest_only"))
    if "all_versions" in strategy:
        row.counts_comparable = False
        return
    template_ids = _counted_ids(template)
    row.expected_documents = sum(
        [await _expected_document_total(tid, namespace) for tid in template_ids]
    )
    total_rows = 0
    async with pool.acquire() as conn:
        for vt in version_tables.values():
            total_rows += int(await conn.fetchval(
                f'SELECT count(*) FROM "{schema}"."{vt}" '  # nosec B608  # identifiers validated by _safe_ident / ensure_*, values bound
                "WHERE status <> 'deleted' AND template_id = ANY($1::text[])",
                template_ids,
            ) or 0)
    row.actual_rows = total_rows
    row.counts_match = row.expected_documents == row.actual_rows
