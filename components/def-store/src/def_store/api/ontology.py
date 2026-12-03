"""API endpoints for ontology term-relation management and traversal."""

import math
from typing import Literal

from fastapi import APIRouter, Body, Depends, Query

from wip_auth import (
    AmbiguousItems,
    SubmittedIds,
    UserIdentity,
    check_namespace_permission,
    resolve_bulk_ids,
    resolve_namespace_filter,
    resolve_or_404,
    resolve_term_by_fields_or_404,
)

from ..models.api_models import (
    BulkResponse,
    CreateTermRelationRequest,
    DeleteTermRelationRequest,
    TermRelationListResponse,
    TermRelationResponse,
    TraversalResponse,
)
from ..services.ontology_service import OntologyService
from .auth import require_api_key

router = APIRouter(prefix="/ontology", tags=["Ontology"])


# =============================================================================
# RELATIONSHIP CRUD
# =============================================================================

@router.post(
    "/term-relations",
    response_model=BulkResponse,
    summary="Create term relations"
)
async def create_term_relations(
    items: list[CreateTermRelationRequest] = Body(...),
    namespace: str = Query(..., description="Namespace"),
    identity: UserIdentity = Depends(require_api_key),
) -> BulkResponse:
    """
    Create one or more typed relations between terms.

    relation_type must be a value registered in the _ONTOLOGY_RELATIONSHIP_TYPES
    system terminology; an unregistered type is rejected. Seeded defaults include
    is_a, has_subtype, part_of, has_part, maps_to, mapped_from, related_to,
    finding_site, causative_agent, regulates, positively_regulates,
    negatively_regulates. To use a custom type, add it to that terminology first
    (OBO Graph import auto-creates any type it references).
    """
    await check_namespace_permission(identity, namespace, "write")

    # Write door: an endpoint id selects what the new edge connects, so
    # resolution must ask Registry, not the read cache. Items carrying
    # source_terminology / target_terminology resolve their id as an
    # opaque value through the field door.
    # An endpoint several terms bear is answered per item as ambiguous,
    # never written.
    # A refusal names each endpoint as submitted, so a hidden term reads as
    # an unknown one.
    submitted = SubmittedIds(items, "source_term_id", "target_term_id")
    held = AmbiguousItems(
        items,
        await resolve_bulk_ids(
            items, "source_term_id", "term", namespace,
            terminology_field="source_terminology", bypass_cache=True,
        ),
        await resolve_bulk_ids(
            items, "target_term_id", "term", namespace,
            terminology_field="target_terminology", bypass_cache=True,
        ),
    )
    items = held.items

    results = await OntologyService.create_term_relations(namespace, items)
    # A duplicate relation is "skipped", which counts as succeeded
    succeeded = sum(1 for r in results if r.status in ("created", "skipped"))
    return submitted.answer(held.answer(BulkResponse(
        results=results,
        total=len(results),
        succeeded=succeeded,
        failed=len(results) - succeeded,
    )))


@router.get(
    "/term-relations",
    response_model=TermRelationListResponse,
    summary="List relations for a term"
)
async def list_term_relations(
    term_id: str = Query(..., description="Term ID to query relations for"),
    direction: Literal["outgoing", "incoming", "both"] = Query("outgoing", description="Direction: outgoing, incoming, or both"),
    relation_type: str | None = Query(None, description="Filter by relation type"),
    namespace: str | None = Query(default=None, description="Namespace (omit for all accessible)"),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=1000, description="Page size (max 1000)"),
    terminology: str | None = Query(
        None,
        description="Terminology scoping a value-form term identifier. When "
                    "present, the identifier is treated as the OPAQUE raw value "
                    "(never colon-parsed) — required for values that themselves "
                    "contain ':' (OBO ids like GO:0000278).",
    ),
    identity: UserIdentity = Depends(require_api_key),
) -> TermRelationListResponse:
    """List relations for a term, with optional direction and type filtering."""
    ns_filter = await resolve_namespace_filter(identity, namespace)

    # Resolve term_id synonym
    if terminology is not None:
        # Field-form door: the identifier is the raw value, uninterpreted
        term_id = await resolve_term_by_fields_or_404(
            term_id, terminology, namespace, param_name="term_id", readable=True,
        )
    else:
        # strict: with no namespace to resolve a value in, an identifier
        # that resolves to nothing is refused, not passed through as a raw
        # id that matches nothing (an empty 200)
        term_id = await resolve_or_404(
            term_id, "term", namespace, param_name="term_id", strict=True, readable=True,
        )

    items, total = await OntologyService.list_term_relations(
        term_id=term_id,
        ns_filter=ns_filter.query,
        direction=direction,
        relation_type=relation_type,
        page=page,
        page_size=page_size,
    )
    return TermRelationListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        pages=math.ceil(total / page_size) if total > 0 else 0,
    )


@router.delete(
    "/term-relations",
    response_model=BulkResponse,
    summary="Delete term relations"
)
async def delete_term_relations(
    items: list[DeleteTermRelationRequest] = Body(...),
    namespace: str = Query(..., description="Namespace"),
    identity: UserIdentity = Depends(require_api_key),
) -> BulkResponse:
    """
    Delete one or more relations: soft (status inactive), or permanently
    with hard_delete=true in a namespace whose deletion_mode is 'full'.
    """
    await check_namespace_permission(identity, namespace, "write")

    # Write door: the resolved pair selects which edge gets deleted —
    # resolution must ask Registry, not the read cache. Field-scoped
    # items resolve their id as an opaque value.
    # An endpoint several terms bear is answered per item as ambiguous,
    # never written.
    # A refusal names each endpoint as submitted, so a hidden term reads as
    # an unknown one.
    submitted = SubmittedIds(items, "source_term_id", "target_term_id")
    held = AmbiguousItems(
        items,
        await resolve_bulk_ids(
            items, "source_term_id", "term", namespace,
            terminology_field="source_terminology", bypass_cache=True,
        ),
        await resolve_bulk_ids(
            items, "target_term_id", "term", namespace,
            terminology_field="target_terminology", bypass_cache=True,
        ),
    )
    items = held.items

    results = await OntologyService.delete_term_relations(namespace, items)
    succeeded = sum(1 for r in results if r.status in ("deleted", "skipped"))
    return submitted.answer(held.answer(BulkResponse(
        results=results,
        total=len(results),
        succeeded=succeeded,
        failed=len(results) - succeeded,
    )))


@router.get(
    "/term-relations/all",
    response_model=TermRelationListResponse,
    summary="List all relations (for batch sync)"
)
async def list_all_term_relations(
    namespace: str | None = Query(default=None, description="Namespace (omit for all accessible)"),
    relation_type: str | None = Query(None, description="Filter by type"),
    source_terminology_id: str | None = Query(None, description="Filter by source terminology ID"),
    status: str = Query(
        "active",
        description="Filter by status; empty string = all statuses",
    ),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=1000, description="Page size (max 1000)"),
    identity: UserIdentity = Depends(require_api_key),
) -> TermRelationListResponse:
    """
    List all relations (paginated).

    Unlike the per-term list endpoint, this returns ALL relations,
    useful for batch sync and export operations. Use source_terminology_id
    to filter to a specific terminology. Omit namespace for cross-namespace results.

    Status semantics: omitted defaults to 'active' (existing batch-sync
    callers depend on that default); an explicit empty string means all
    statuses. An empty string must never become a literal filter — it
    would silently match nothing, and an exporter asking for everything
    would archive zero relations and lose data.
    """
    ns_filter = await resolve_namespace_filter(identity, namespace)

    # Resolve source_terminology_id synonym if provided
    if source_terminology_id:
        source_terminology_id = await resolve_or_404(
            source_terminology_id, "terminology", namespace,
            param_name="source_terminology_id", strict=True, readable=True,
        )

    items, total = await OntologyService.list_all_term_relations(
        ns_filter=ns_filter.query,
        relation_type=relation_type,
        source_terminology_id=source_terminology_id,
        status=status or None,
        page=page,
        page_size=page_size,
    )
    return TermRelationListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        pages=math.ceil(total / page_size) if total > 0 else 0,
    )


# =============================================================================
# TRAVERSAL QUERIES
# =============================================================================

@router.get(
    "/terms/{term_id:path}/ancestors",
    response_model=TraversalResponse,
    summary="Get ancestors of a term"
)
async def get_ancestors(
    term_id: str,
    relation_type: str = Query("is_a", description="Relation type to traverse"),
    namespace: str = Query(..., description="Namespace"),
    max_depth: int = Query(10, ge=1, le=50, description="Maximum traversal depth"),
    terminology: str | None = Query(
        None,
        description="Terminology scoping a value-form term identifier. When "
                    "present, the identifier is treated as the OPAQUE raw value "
                    "(never colon-parsed) — required for values that themselves "
                    "contain ':' (OBO ids like GO:0000278).",
    ),
    identity: UserIdentity = Depends(require_api_key),
) -> TraversalResponse:
    """
    Traverse upward from a term, following outgoing relations of the given type.

    For is_a relations, also follows parent_term_id links for backward
    compatibility with simple hierarchical terminologies.
    """
    await check_namespace_permission(identity, namespace, "read")

    if terminology is not None:
        # Field-form door: the identifier is the raw value, uninterpreted
        term_id = await resolve_term_by_fields_or_404(
            term_id, terminology, namespace, param_name="term_id", readable=True,
        )
    else:
        term_id = await resolve_or_404(term_id, "term", namespace, param_name="term_id", readable=True)

    return await OntologyService.get_ancestors(
        term_id=term_id,
        namespace=namespace,
        relation_type=relation_type,
        max_depth=max_depth,
    )


@router.get(
    "/terms/{term_id:path}/descendants",
    response_model=TraversalResponse,
    summary="Get descendants of a term"
)
async def get_descendants(
    term_id: str,
    relation_type: str = Query("is_a", description="Relation type to traverse"),
    namespace: str = Query(..., description="Namespace"),
    max_depth: int = Query(10, ge=1, le=50, description="Maximum traversal depth"),
    terminology: str | None = Query(
        None,
        description="Terminology scoping a value-form term identifier. When "
                    "present, the identifier is treated as the OPAQUE raw value "
                    "(never colon-parsed) — required for values that themselves "
                    "contain ':' (OBO ids like GO:0000278).",
    ),
    identity: UserIdentity = Depends(require_api_key),
) -> TraversalResponse:
    """
    Traverse downward from a term, following incoming relations of the given type.

    For is_a relations, also includes children via parent_term_id.
    """
    await check_namespace_permission(identity, namespace, "read")

    if terminology is not None:
        # Field-form door: the identifier is the raw value, uninterpreted
        term_id = await resolve_term_by_fields_or_404(
            term_id, terminology, namespace, param_name="term_id", readable=True,
        )
    else:
        term_id = await resolve_or_404(term_id, "term", namespace, param_name="term_id", readable=True)

    return await OntologyService.get_descendants(
        term_id=term_id,
        namespace=namespace,
        relation_type=relation_type,
        max_depth=max_depth,
    )


@router.get(
    "/terms/{term_id:path}/parents",
    response_model=list[TermRelationResponse],
    summary="Get direct parents of a term"
)
async def get_parents(
    term_id: str,
    relation_type: str = Query("is_a", description="Relation type to follow"),
    namespace: str = Query(..., description="Namespace"),
    terminology: str | None = Query(
        None,
        description="Terminology scoping a value-form term identifier. When "
                    "present, the identifier is treated as the OPAQUE raw value "
                    "(never colon-parsed) — required for values that themselves "
                    "contain ':' (OBO ids like GO:0000278).",
    ),
    identity: UserIdentity = Depends(require_api_key),
) -> list[TermRelationResponse]:
    """
    Get immediate parents of a term (non-transitive).

    Follows outgoing relations of the given type. For is_a, also includes
    the parent_term_id link (backward compatibility).
    """
    await check_namespace_permission(identity, namespace, "read")

    if terminology is not None:
        # Field-form door: the identifier is the raw value, uninterpreted
        term_id = await resolve_term_by_fields_or_404(
            term_id, terminology, namespace, param_name="term_id", readable=True,
        )
    else:
        term_id = await resolve_or_404(term_id, "term", namespace, param_name="term_id", readable=True)

    return await OntologyService.get_parents(term_id, namespace, relation_type=relation_type)


@router.get(
    "/terms/{term_id:path}/children",
    response_model=list[TermRelationResponse],
    summary="Get direct children of a term"
)
async def get_children(
    term_id: str,
    relation_type: str = Query("is_a", description="Relation type to follow"),
    namespace: str = Query(..., description="Namespace"),
    terminology: str | None = Query(
        None,
        description="Terminology scoping a value-form term identifier. When "
                    "present, the identifier is treated as the OPAQUE raw value "
                    "(never colon-parsed) — required for values that themselves "
                    "contain ':' (OBO ids like GO:0000278).",
    ),
    identity: UserIdentity = Depends(require_api_key),
) -> list[TermRelationResponse]:
    """
    Get immediate children of a term (non-transitive).

    Follows incoming relations of the given type. For is_a, also includes
    children linked via parent_term_id (backward compatibility).
    """
    await check_namespace_permission(identity, namespace, "read")

    if terminology is not None:
        # Field-form door: the identifier is the raw value, uninterpreted
        term_id = await resolve_term_by_fields_or_404(
            term_id, terminology, namespace, param_name="term_id", readable=True,
        )
    else:
        term_id = await resolve_or_404(term_id, "term", namespace, param_name="term_id", readable=True)

    return await OntologyService.get_children(term_id, namespace, relation_type=relation_type)
