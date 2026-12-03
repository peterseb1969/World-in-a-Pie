"""Table View API endpoint for per-template flattened document views.

Provides a "template as table" view where each document is one or more rows,
with array fields optionally flattened into multiple rows.

Use cases:
- Transactional apps treating templates as database tables
- CSV exports for downstream processing
- Reporting and data analysis
"""

import json
from collections.abc import AsyncIterator
from enum import StrEnum
from itertools import product
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from wip_auth import (
    UserIdentity,
    check_readable,
    miss_detail,
    resolve_namespace_filter,
    resolve_or_404,
)
from wip_auth.csv_cells import escape_cell

from ..models.document import Document, DocumentStatus
from ..services.document_service import DocumentService
from ..services.file_validation import content_disposition
from ..services.namespace_scope import and_namespace
from ..services.template_store_client import get_template_store_client
from .auth import require_api_key

router = APIRouter(prefix="/table", tags=["Table View"])


# ============================================================================
# Models
# ============================================================================

class TableFormat(StrEnum):
    """Output format for table view."""
    JSON = "json"
    CSV = "csv"


class TableColumn(BaseModel):
    """Metadata about a column in the table view."""
    name: str = Field(..., description="Column name (field path)")
    label: str = Field(..., description="Human-readable label")
    type: str = Field(
        ...,
        description=(
            "Field type (string, number, etc.). On an array column, the type "
            "of its items, or 'unknown' when the field declares no "
            "array_item_type (its items are not validated one by one)"
        ),
    )
    is_array: bool = Field(default=False, description="Whether this is an array field")
    is_flattened: bool = Field(
        default=False,
        description=(
            "True on an array column when array_handling is 'flattened' (no "
            "document on this page exceeded max_cross_product, so every "
            "document's arrays were expanded into rows); False on every column "
            "whenever array_handling is 'json' or 'none', even if most rows on "
            "the page were expanded"
        ),
    )


class TableViewResponse(BaseModel):
    """Response from table view endpoint."""
    template_id: str
    template_value: str
    template_label: str
    columns: list[TableColumn] = Field(
        ...,
        description="Column definitions for the table"
    )
    rows: list[dict[str, Any]] = Field(
        ...,
        description="Flattened document rows"
    )
    total_documents: int = Field(
        ...,
        description=(
            "Number of documents (their latest versions) matching the filter, "
            "across all pages, before flattening"
        )
    )
    total_rows: int = Field(
        ...,
        description="Rows on this page after flattening"
    )
    page: int
    page_size: int
    pages: int
    array_handling: Literal["flattened", "json", "none"] = Field(
        ...,
        description=(
            "How arrays were handled on this page: 'json' (at least one "
            "document's arrays exceeded max_cross_product, so its array cells "
            "hold JSON — other documents on the page may still be expanded), "
            "'flattened' (no document on the page exceeded max_cross_product: "
            "each array item has its own row, and an item that is itself an "
            "object or array is a JSON cell), or 'none' (the template has no "
            "array fields, or the page has no documents)"
        )
    )


# ============================================================================
# Helper Functions
# ============================================================================

# The most flattened rows one table-view response carries. Arrays are
# expanded per document up to max_cross_product, so a page could otherwise
# hold page_size x max_cross_product rows (10 million at the limits).
MAX_TABLE_ROWS = 10_000

# The CSV export sends the rows in chunks of about this many characters.
CSV_CHUNK_CHARS = 64 * 1024


async def _template_in(template_id: str, namespace: str | None) -> str:
    """The template a table is for. With ``namespace``, a bare value is that
    namespace's template, as on GET /documents: a value never falls back to
    another namespace, so a shared template is named ``wip:PATIENT`` (or by
    id). Without it, the identifier is passed on as before."""
    if not namespace:
        return template_id
    return await resolve_or_404(template_id, "template", namespace, param_name="template_id")


async def _template_not_found(template_id: str, namespace: str | None) -> str:
    """The 404 detail of every template miss on these routes, an unknown id
    and a template in a namespace the caller cannot read alike, so the answer
    never confirms that a template exists. With ``namespace`` it is the
    resolver's text for that namespace, where the identifier was resolved.
    Without it the identifier was passed on unresolved, so the text is the
    route's own: naming a namespace the caller's key implies would claim a
    search the route never made."""
    if not namespace:
        return "Template not found"
    return await miss_detail(
        template_id, "template", namespace, "Template not found", "template_id",
    )


async def _readable_namespaces(identity: UserIdentity, namespace: str | None) -> dict[str, Any]:
    """The caller's readable-namespace clause, asked before anything is
    resolved in ``namespace``: naming a namespace the caller cannot read is
    refused here, as on ``GET /documents``, and not only once the template has
    been looked up there."""
    return (await resolve_namespace_filter(identity, namespace)).query


async def _documents_query(
    template_id: str,
    status: DocumentStatus | None,
    ns_filter: dict[str, Any],
) -> dict[str, Any]:
    """The documents a table shows: each document's latest version on this
    template, with ``status`` judged on that version, in the namespaces the
    caller can read (or the one named).

    A document's namespace is independent of its template's, so read on the
    template's namespace says nothing about the documents on it. And a
    document can hold several version rows at once (a merge restore with
    older_versions: keep leaves several active), so a status filter alone
    would list one document several times.
    """
    base = and_namespace({"template_id": template_id}, ns_filter)
    try:
        return await DocumentService._latest_versions_query(base, status)
    except ValueError as e:  # more documents than the filter can name
        raise HTTPException(status_code=422, detail=str(e)) from e


def _get_field_value(data: dict[str, Any], field_path: str) -> Any:
    """Get a nested field value from document data."""
    parts = field_path.split(".")
    value = data
    for part in parts:
        if isinstance(value, dict) and part in value:
            value = value[part]
        else:
            return None
    return value


def _flatten_field_path(prefix: str, field_name: str) -> str:
    """Create a flattened field path."""
    if prefix:
        return f"{prefix}.{field_name}"
    return field_name


def _extract_columns_from_template(
    template: dict[str, Any],
    prefix: str = ""
) -> list[TableColumn]:
    """Extract column definitions from template fields."""
    columns = []

    for field in template.get("fields", []):
        field_name = field["name"]
        field_path = _flatten_field_path(prefix, field_name)
        field_type = field["type"]
        label = field.get("label", field_name)

        if field_type == "object" and field.get("template_ref"):
            # Nested object - we don't resolve template refs for now
            # Just include it as a JSON column
            columns.append(TableColumn(
                name=field_path,
                label=label,
                type="object",
                is_array=False,
                is_flattened=False
            ))
        elif field_type == "array":
            columns.append(TableColumn(
                name=field_path,
                label=label,
                # A template serves the key with null when no item type was
                # declared, which a .get() default does not replace.
                type=field.get("array_item_type") or "unknown",
                is_array=True,
                is_flattened=False  # Updated during processing
            ))
        else:
            columns.append(TableColumn(
                name=field_path,
                label=label,
                type=field_type,
                is_array=False,
                is_flattened=False
            ))

    return columns


def _count_array_cross_product(data: dict[str, Any], array_fields: list[str]) -> int:
    """Count the cross-product size of multiple arrays."""
    sizes = []
    for field_path in array_fields:
        value = _get_field_value(data, field_path)
        if isinstance(value, list):
            sizes.append(max(len(value), 1))
        else:
            sizes.append(1)

    result = 1
    for size in sizes:
        result *= size
    return result


def _page_array_handling(handlings: set[str]) -> Literal["flattened", "json", "none"]:
    """One label for the whole page, from what each of its documents did.

    The label has to hold for every row on the page, so 'json' outranks
    'flattened': a page with any JSON array cell is not a flattened page,
    however many of its documents were expanded. Taking the last document's
    handling instead — which a plain overwrite does — let a page whose first
    document overflowed max_cross_product report 'flattened' while its cells
    held JSON.
    """
    if "json" in handlings:
        return "json"
    if "flattened" in handlings:
        return "flattened"
    return "none"


def _flatten_document(
    doc: Document,
    columns: list[TableColumn],
    array_fields: list[str],
    max_cross_product: int = 1000
) -> tuple[list[dict[str, Any]], Literal["flattened", "json", "none"]]:
    """
    Flatten a document into one or more rows.

    Returns:
        Tuple of (rows, array_handling) where array_handling is 'flattened',
        'json', or 'none' (document contains no arrays)
    """
    data = doc.data

    # Base row with non-array fields and metadata
    base_row = {
        "_document_id": doc.document_id,
        "_version": doc.version,
        "_identity_hash": doc.identity_hash,
        "_status": doc.status.value,
        "_created_at": doc.created_at.isoformat() if doc.created_at else None,
        "_updated_at": doc.updated_at.isoformat() if doc.updated_at else None,
    }

    # Extract non-array values
    for col in columns:
        if not col.is_array:
            value = _get_field_value(data, col.name)
            if isinstance(value, dict):
                # Keep objects as JSON
                base_row[col.name] = json.dumps(value)
            else:
                base_row[col.name] = value

    # Handle arrays
    if not array_fields:
        return [base_row], "none"

    # Check cross-product size
    cross_product_size = _count_array_cross_product(data, array_fields)

    if cross_product_size > max_cross_product:
        # Too large - keep arrays as JSON
        for field_path in array_fields:
            value = _get_field_value(data, field_path)
            # None stays empty; an empty array or object is "[]" / "{}",
            # not erased into a missing value.
            base_row[field_path] = json.dumps(value) if value is not None else None
        return [base_row], "json"

    # Flatten arrays via cross-product
    array_values = []
    for field_path in array_fields:
        value = _get_field_value(data, field_path)
        if isinstance(value, list) and len(value) > 0:
            array_values.append([(field_path, v) for v in value])
        else:
            array_values.append([(field_path, value)])

    # Generate cross-product
    rows = []
    if array_values:
        for combo in product(*array_values):
            row = base_row.copy()
            for field_path, value in combo:
                # An object or array item is JSON, like every other object
                # cell — written raw, CSV got its Python repr ({'a': 1}).
                row[field_path] = (
                    json.dumps(value) if isinstance(value, (dict, list)) else value
                )
            rows.append(row)
    else:
        rows.append(base_row)

    return rows, "flattened"


# ============================================================================
# Endpoint
# ============================================================================

@router.get(
    "/{template_id}",
    response_model=TableViewResponse,
    summary="Get flattened table view of documents",
    description="""
Get documents for a template in a flattened table format.

This endpoint treats the template as a database table, returning documents as rows.
Array fields can be flattened into multiple rows (cross-product) or kept as JSON.

**Array Handling:**
- 0 arrays: 1 row per document
- 1 array: Flatten into multiple rows
- 2+ arrays, cross-product ≤ max_cross_product rows (default 1000, tunable up to 10000): Cross-product (flatten all)
- 2+ arrays, cross-product > max_cross_product rows: Keep arrays as JSON fields

**Row cap:** one response carries at most 10,000 flattened rows; a page that
flattens to more is refused (422): lower page_size or max_cross_product. The
CSV export is not capped (it streams).

**Metadata Columns:**
All rows include system columns prefixed with underscore:
- `_document_id`: Document ID
- `_version`: Document version
- `_identity_hash`: Identity hash
- `_status`: Document status
- `_created_at`: Creation timestamp
- `_updated_at`: Last update timestamp

**Access:** the caller needs read on the namespace the template lives in —
the table's columns are the template's full declared layout (inherited
fields included), and a template's schema is shown only to readers of its
namespace, as the template store's own reads do. Without it the answer is
404, even when the caller can read documents on the template in another
namespace; read those through `GET /documents?namespace=…` with
`template_id` set to the template's canonical id or `ns:VALUE` (a bare
value is resolved in `namespace`, not the template's), or with
`template_value=…`, which filters on the value the documents carry.
The rows are then limited to the namespaces the caller can read.
    """
)
async def get_table_view(
    template_id: str,
    status: DocumentStatus | None = Query(
        DocumentStatus.ACTIVE,
        description="Filter by document status"
    ),
    namespace: str | None = Query(
        None,
        description=(
            "Only documents in this namespace, which is also where a bare "
            "template value is resolved (a shared template: wip:PATIENT or "
            "its id). Without it, the documents of every namespace the caller "
            "can read."
        ),
    ),
    page: int = Query(1, ge=1, description="Page number"),
    # Default 100 (not the platform-wide 50) is deliberate: table view serves a
    # spreadsheet-like surface of cheap flat row projections, and the MCP
    # get_table_view tool mirrors the same default.
    page_size: int = Query(100, ge=1, le=1000, description="Rows per page"),
    max_cross_product: int = Query(
        1000,
        ge=1,
        le=10000,
        description="Max cross-product rows before falling back to JSON arrays"
    ),
    identity: UserIdentity = Depends(require_api_key)
):
    """Get flattened table view for a template."""

    # Read on the namespace is decided before anything is resolved in it.
    ns_filter = await _readable_namespaces(identity, namespace)

    # Fetch template (resolve synonym first)
    template_client = get_template_store_client()
    template = await template_client.get_template_resolved(
        await _template_in(template_id, namespace)
    )

    if not template:
        # The same text a hidden template gets below: the answer never tells
        # a template that exists elsewhere from one that does not exist.
        raise HTTPException(status_code=404, detail=await _template_not_found(template_id, namespace))

    # Use canonical template_id from resolved template
    canonical_template_id = template.get("template_id", template_id)

    # The columns are the template's whole resolved layout: only readers of
    # the template's namespace see it (the template store gates its own reads
    # the same way). Reading documents on it elsewhere is not enough.
    ns = template.get("namespace")
    if not ns:
        raise HTTPException(status_code=500, detail="Template response missing namespace")
    # A template the caller cannot read answers as one that does not exist.
    await check_readable(identity, ns, await _template_not_found(template_id, namespace))

    # Extract column definitions and identify array fields
    columns = _extract_columns_from_template(template)
    array_fields = [col.name for col in columns if col.is_array]

    query_filter = await _documents_query(canonical_template_id, status, ns_filter)

    # Count total documents
    total_documents = await Document.find(query_filter).count()

    if total_documents == 0:
        return TableViewResponse(
            template_id=canonical_template_id,
            template_value=template.get("value", ""),
            template_label=template.get("label", ""),
            columns=columns,
            rows=[],
            total_documents=0,
            total_rows=0,
            page=page,
            page_size=page_size,
            pages=0,
            array_handling="none"
        )

    # Fetch documents and flatten
    # Note: Pagination is complex with flattening. We paginate by source documents,
    # then the actual row count may exceed page_size due to array expansion.
    skip = (page - 1) * page_size
    documents = await Document.find(query_filter).skip(skip).limit(page_size).to_list()

    all_rows = []
    handlings: set[str] = set()

    for doc in documents:
        rows, handling = _flatten_document(doc, columns, array_fields, max_cross_product)
        all_rows.extend(rows)
        if len(all_rows) > MAX_TABLE_ROWS:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"This page flattens to more than {MAX_TABLE_ROWS} rows. Lower "
                    "page_size, or lower max_cross_product so wide arrays stay JSON "
                    "cells; the CSV export streams any size."
                ),
            )
        handlings.add(handling)

    # One label for a page of documents, and it must hold for every row on it
    # (see _page_array_handling).
    array_handling = _page_array_handling(handlings)

    # Update column metadata based on actual handling
    if array_handling == "flattened":
        for col in columns:
            if col.is_array:
                col.is_flattened = True

    # Calculate pagination
    pages = (total_documents + page_size - 1) // page_size

    return TableViewResponse(
        template_id=canonical_template_id,
        template_value=template.get("value", ""),
        template_label=template.get("label", ""),
        columns=columns,
        rows=all_rows,
        total_documents=total_documents,
        total_rows=len(all_rows),
        page=page,
        page_size=page_size,
        pages=pages,
        array_handling=array_handling
    )


@router.get(
    "/{template_id}/csv",
    summary="Export table view as CSV",
    description="""
Export documents for a template as a CSV file.

Same flattening logic as the JSON endpoint applies.

**Access:** the caller needs read on the namespace the template lives in —
the table's columns are the template's full declared layout (inherited
fields included), and a template's schema is shown only to readers of its
namespace, as the template store's own reads do. Without it the answer is
404, even when the caller can read documents on the template in another
namespace; read those through `GET /documents?namespace=…` with
`template_id` set to the template's canonical id or `ns:VALUE` (a bare
value is resolved in `namespace`, not the template's), or with
`template_value=…`, which filters on the value the documents carry.
The rows are then limited to the namespaces the caller can read.
    """
)
async def export_table_csv(
    template_id: str,
    status: DocumentStatus | None = Query(
        DocumentStatus.ACTIVE,
        description="Filter by document status"
    ),
    namespace: str | None = Query(
        None,
        description=(
            "Only documents in this namespace, which is also where a bare "
            "template value is resolved (a shared template: wip:PATIENT or "
            "its id). Without it, the documents of every namespace the caller "
            "can read."
        ),
    ),
    max_cross_product: int = Query(
        1000,
        ge=1,
        le=10000,
        description="Max cross-product rows before falling back to JSON arrays"
    ),
    include_metadata: bool = Query(
        True,
        description="Include _document_id, _version, etc. columns"
    ),
    identity: UserIdentity = Depends(require_api_key)
):
    """Export table view as CSV."""
    import csv
    import io

    # Read on the namespace is decided before anything is resolved in it.
    ns_filter = await _readable_namespaces(identity, namespace)

    # Fetch template (resolve synonym via template-store client)
    template_client = get_template_store_client()
    template = await template_client.get_template_resolved(
        await _template_in(template_id, namespace)
    )

    if not template:
        # The same text a hidden template gets below: the answer never tells
        # a template that exists elsewhere from one that does not exist.
        raise HTTPException(status_code=404, detail=await _template_not_found(template_id, namespace))

    canonical_template_id = template.get("template_id", template_id)

    # The columns are the template's whole resolved layout: only readers of
    # the template's namespace see it (the template store gates its own reads
    # the same way). Reading documents on it elsewhere is not enough.
    ns = template.get("namespace")
    if not ns:
        raise HTTPException(status_code=500, detail="Template response missing namespace")
    # A template the caller cannot read answers as one that does not exist.
    await check_readable(identity, ns, await _template_not_found(template_id, namespace))

    # Extract column definitions and identify array fields
    columns = _extract_columns_from_template(template)
    array_fields = [col.name for col in columns if col.is_array]

    query_filter = await _documents_query(canonical_template_id, status, ns_filter)

    metadata_cols = ["_document_id", "_version", "_identity_hash", "_status", "_created_at", "_updated_at"]
    data_cols = [col.name for col in columns]
    csv_columns = metadata_cols + data_cols if include_metadata else data_cols
    disposition = {
        "Content-Disposition": content_disposition(f'{template.get("value", template_id)}.csv')
    }

    # No documents: an empty body, as before (no header line either).
    if await Document.find(query_filter).first_or_none() is None:
        return Response(content="", media_type="text/csv", headers=disposition)

    async def rows() -> AsyncIterator[str]:
        """The CSV, one document at a time from a cursor, so an export of
        any size holds one document's rows in memory, not the whole table.
        Header and cells are formula-escaped (wip_auth.csv_cells): document
        values and field names would otherwise run as spreadsheet formulas."""
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=csv_columns, extrasaction='ignore')
        writer.writerow({c: escape_cell(c) for c in csv_columns})
        async for doc in Document.find(query_filter):
            flat, _ = _flatten_document(doc, columns, array_fields, max_cross_product)
            for row in flat:
                writer.writerow({k: escape_cell(v) for k, v in row.items() if k in csv_columns})
            if buf.tell() >= CSV_CHUNK_CHARS:
                yield buf.getvalue()
                buf.seek(0)
                buf.truncate()
        if buf.tell():
            yield buf.getvalue()

    # The first chunk is produced before the response starts, so a failure
    # up to it answers an error status instead of 200 with an empty body. A
    # failure after it can only end the stream early: the status has been
    # sent.
    stream = rows()
    first = await anext(stream, "")

    async def body() -> AsyncIterator[str]:
        yield first
        async for chunk in stream:
            yield chunk

    return StreamingResponse(body(), media_type="text/csv", headers=disposition)
