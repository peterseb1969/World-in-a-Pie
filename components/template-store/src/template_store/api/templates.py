"""Template API endpoints."""

import asyncio
import logging
import math
from collections.abc import Coroutine
from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query

from wip_auth import (
    AmbiguousItems,
    SubmittedIds,
    UserIdentity,
    can_read,
    check_entity_permission,
    check_namespace_permission,
    check_readable,
    entity_write_refusals,
    miss_detail,
    permission_sufficient,
    require_current_identity,
    resolution_miss,
    resolve_accessible_namespaces,
    resolve_bulk_ids,
    resolve_namespace_filter,
    resolve_or_404,
    resolve_permission,
)
from wip_auth.fastapi_helpers import unresolved_detail
from wip_auth.permissions import PERMISSION_UNAVAILABLE
from wip_auth.registry_client import RegistryUnavailableError

from ..models.api_models import (
    ActivateTemplateResponse,
    AddEndpointsRequest,
    BulkResponse,
    BulkResultItem,
    CascadeResponse,
    CreateTemplateRequest,
    DeleteItem,
    TemplateListResponse,
    TemplateReactivateResponse,
    TemplateResponse,
    UpdateTemplateItem,
    ValidateTemplateRequest,
    ValidateTemplateResponse,
)
from ..models.template import Template
from ..services.dependency_service import DependencyService, TemplateDependencies
from ..services.errors import TemplateError, TemplateUnresolvable, error_fields
from ..services.inheritance_service import InheritanceService
from ..services.portable import template_with_portable_refs
from ..services.registry_client import RegistryError
from ..services.template_service import TemplateService
from .auth import require_api_key

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/templates",
    tags=["Templates"],
    dependencies=[Depends(require_api_key)]
)


async def _gate_unresolvable(
    exc: TemplateUnresolvable, raw: TemplateResponse | None, not_found: str,
) -> None:
    """Let a TemplateUnresolvable through only to a caller who may read it.

    The resolving routes check read permission after fetching; a 409 for a
    template the caller cannot read would confirm that it exists, which the
    404 on denial is there to hide. ``raw`` is the same template unresolved.
    ``not_found`` is the door's own text for a template it does not find
    (no default: a door that left it out answered a hidden template
    differently from a missing one).
    """
    if raw is None:
        raise HTTPException(status_code=404, detail="Template not found") from exc
    await check_readable(require_current_identity(), raw.namespace, not_found)
    raise exc


# Shared `refs` query parameter for the single-template read routes.
# Stored references are canonical UUIDs (instance-specific); the portable
# form serves value names that re-create the template on any instance.
_REFS_QUERY = Query(
    "canonical",
    pattern="^(canonical|portable)$",
    description=(
        "Reference form for field references and extends: 'canonical' (default) "
        "returns the stored UUIDs; 'portable' maps each one to its referent's "
        "value name — bare within the template's own namespace, 'ns:VALUE' "
        "across namespaces — so the definition can be re-created on another "
        "instance (seed files, cross-instance export)."
    ),
)


@router.post("", response_model=BulkResponse)
async def create_templates(
    items: list[CreateTemplateRequest] = Body(...),
    on_conflict: str = Query(
        default="error",
        description=(
            "Deprecated — retained for API compatibility, no longer selects "
            "behavior (though a value other than 'error'/'validate' is still "
            "rejected with HTTP 400). Template create is an upsert: a new (namespace, value) "
            "creates version 1; an existing one returns 'unchanged' for an "
            "identical schema or bumps to version N+1 for any difference, "
            "with a structured diff in the item's details. Identity-bearing "
            "or immutable differences (identity_fields, usage, versioned, "
            "edge endpoint lists) are rejected per item instead of versioned."
        ),
    ),
):
    """
    Create one or more templates (upsert semantics).

    The template's identity is (namespace, value): creating an existing
    value is a version event, not an error — identical schemas return
    'unchanged', any difference creates the next version and reports the
    diff. Namespace is specified per item (required — no default).

    A Registry that stops answering part-way is reported on that item and every
    one after it (`registry_error`, `details.rule: registry_unavailable`) inside
    the 200; the templates it wrote before it stand. A 503 from this route
    means nothing was written.
    """
    if on_conflict not in ("error", "validate"):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid on_conflict value: {on_conflict!r}. Must be 'error' or 'validate'.",
        )

    identity = require_current_identity()
    namespaces = {item.namespace for item in items}
    for ns in namespaces:
        await check_namespace_permission(identity, ns, "write")

    try:
        results = await TemplateService.create_templates_with_conflict_policy(
            items=items,
            on_conflict=on_conflict,
        )
    except RegistryError as e:
        raise HTTPException(status_code=502, detail=f"Registry error: {e!s}") from e

    succeeded = sum(1 for r in results if r.status != "error")
    failed = sum(1 for r in results if r.status == "error")
    return BulkResponse(results=results, total=len(results), succeeded=succeeded, failed=failed)


@router.get("", response_model=TemplateListResponse)
async def list_templates(
    namespace: str | None = Query(default=None, description="Namespace to query (omit for all)"),
    status: str | None = Query(None, description="Filter by status"),
    extends: str | None = Query(None, description="Filter by parent template"),
    value: str | None = Query(None, description="Filter by template value (shows all versions)"),
    latest_only: bool = Query(False, description="Only return latest version of each template"),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=1000, description="Items per page"),
    sort_by: Literal["value", "label", "created_at", "updated_at", "version"] | None = Query(None, description="Sort field: value, label, created_at, updated_at, version"),
    sort_order: Literal["asc", "desc"] | None = Query(None, description="Sort direction: asc or desc"),
):
    """
    List templates with pagination.

    Supports filtering by status, parent template, and value.
    Use latest_only=true to only show the most recent version of each template.
    """
    identity = require_current_identity()
    ns_filter = await resolve_namespace_filter(identity, namespace)

    # Resolve extends synonym if provided. Strict: an identifier that cannot
    # be resolved (a bare value with no namespace to read it in) is a 404,
    # never a filter that matches nothing and answers an empty page.
    if extends:
        extends = await resolve_or_404(
            extends, "template", namespace, param_name="extends", strict=True,
            readable=True,
        )

    templates, total = await TemplateService.list_templates(
        status=status,
        extends=extends,
        value=value,
        latest_only=latest_only,
        page=page,
        page_size=page_size,
        ns_filter=ns_filter.query,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    return TemplateListResponse(
        items=templates,
        total=total,
        page=page,
        page_size=page_size,
        pages=math.ceil(total / page_size) if total > 0 else 0
    )


# NOTE: declared before "/{template_id}" so the literal "/stamp" path is not
# captured as a template_id by the dynamic route below.
@router.get("/stamp")
async def get_namespace_template_stamp(
    namespace: str = Query(..., description="Namespace to stamp"),
):
    """Change-detection stamp for all templates in a namespace.

    Returns ``{"namespace": ..., "stamp": "<count>:<max_updated_at>"}`` — a
    single cheap value a template-caching consumer (e.g. document-store) polls
    per namespace to decide whether its cached templates are still valid,
    rather than re-fetching every template. `count` catches creates/deletes;
    `max(updated_at)` catches updates and status flips (deactivate/reactivate).
    """
    identity = require_current_identity()
    # The stamp reveals namespace existence, template count, and last-change
    # time — namespaced data, so it is grant-gated like any other read (no
    # grant → 404, existence not leaked). The document-store cache polls it
    # with a service key, which passes every namespace check.
    await check_namespace_permission(identity, namespace, "read")
    stamp = await TemplateService.get_namespace_template_stamp(namespace)
    return {"namespace": namespace, "stamp": stamp}


@router.get("/{template_id}", response_model=TemplateResponse)
async def get_template(
    template_id: str,
    version: int | None = Query(None, description="Specific version (default: latest)"),
    namespace: str | None = Query(None, description="Namespace for synonym resolution"),
    refs: str = _REFS_QUERY,
):
    """
    Get a template by ID or synonym value.

    Accepts canonical UUID or human-readable value (e.g., "PATIENT").
    Template IDs are stable across versions. Without a version parameter,
    returns the latest version. Returns the template with inheritance resolved
    (all fields from parent templates merged).
    """
    # Resolve synonym if not canonical UUID (e.g., "PATIENT" → UUID)
    resolved_id = await resolve_or_404(template_id, "template", namespace, param_name="template_id")
    # An id in a namespace the caller cannot see answers as one that names nothing.
    not_found = await miss_detail(template_id, "template", namespace, "Template not found", "template_id")

    try:
        template = await TemplateService.get_template(template_id=resolved_id, version=version)
        if not template and namespace:
            # Fallback: try as value (requires namespace)
            template = await TemplateService.get_template(value=template_id, version=version, namespace=namespace)
    except TemplateUnresolvable as exc:
        raw = await TemplateService.get_template(
            template_id=resolved_id, version=version, resolve_inheritance=False
        )
        if raw is None and namespace:
            raw = await TemplateService.get_template(
                value=template_id, version=version, resolve_inheritance=False,
                namespace=namespace,
            )
        await _gate_unresolvable(exc, raw, not_found)
    if not template:
        raise HTTPException(status_code=404, detail=not_found)
    # CASE-386 — gate read on the template's actual namespace (prevents
    # cross-namespace schema leakage; the 404 on denial also hides which
    # template IDs exist in which namespace).
    identity = require_current_identity()
    await check_readable(identity, template.namespace, not_found)
    if refs == "portable":
        template = await template_with_portable_refs(template)
    return template


@router.get("/{template_id}/raw", response_model=TemplateResponse)
async def get_template_raw(
    template_id: str,
    version: int | None = Query(None, description="Specific version (default: latest)"),
    namespace: str | None = Query(None, description="Namespace for synonym resolution"),
    refs: str = _REFS_QUERY,
):
    """
    Get a template by ID without inheritance resolution.

    Accepts canonical UUID or human-readable value (e.g., "PATIENT").
    Returns the template as stored in the database, without merging
    fields from parent templates.
    """
    resolved_id = await resolve_or_404(template_id, "template", namespace, param_name="template_id")
    # An id in a namespace the caller cannot see answers as one that names nothing.
    not_found = await miss_detail(template_id, "template", namespace, "Template not found", "template_id")

    template = await TemplateService.get_template(
        template_id=resolved_id, version=version, resolve_inheritance=False
    )
    if not template and namespace:
        template = await TemplateService.get_template(
            value=template_id, version=version, resolve_inheritance=False, namespace=namespace
        )
    if not template:
        raise HTTPException(status_code=404, detail=not_found)
    # CASE-386 — gate read on the template's actual namespace.
    identity = require_current_identity()
    await check_readable(identity, template.namespace, not_found)
    if refs == "portable":
        template = await template_with_portable_refs(template)
    return template


@router.get("/by-value/{value}", response_model=TemplateResponse)
async def get_template_by_value(
    value: str,
    namespace: str | None = Query(default=None, description="Namespace to search in (omit for all accessible)"),
    refs: str = _REFS_QUERY,
):
    """
    Get the latest version of a template by value.

    Returns the template with inheritance resolved.
    To get a specific version, use /by-value/{value}/versions/{version}.
    """
    # CASE-579 — always gate. Explicit namespace → permission-checked scope;
    # omitted → search restricted to the caller's accessible namespaces (for
    # an administrator, every namespace but one locked for deletion), same
    # contract as list_templates. These are
    # value-search routes that can match multiple namespaces, so filter the
    # query rather than re-gating on a single resolved entity (CASE-386
    # pattern doesn't fit here).
    identity = require_current_identity()
    ns_filter = await resolve_namespace_filter(identity, namespace)

    versions = await TemplateService.get_template_versions(value, ns_filter=ns_filter.query)
    if not versions:
        raise HTTPException(status_code=404, detail="Template not found")
    # The first one is the highest version (sorted descending). Served
    # resolved, as the docstring promises; the caller can read its namespace
    # (the query was filtered to readable namespaces).
    latest = versions[0]
    template = latest
    if latest.extends:
        template = await TemplateService.get_template(
            template_id=latest.template_id, version=latest.version
        ) or latest
    if refs == "portable":
        template = await template_with_portable_refs(template)
    return template


@router.get("/by-value/{value}/raw", response_model=TemplateResponse)
async def get_template_by_value_raw(
    value: str,
    namespace: str = Query(..., description="Namespace to search in"),
    refs: str = _REFS_QUERY,
):
    """
    Get the latest version of a template by value without inheritance resolution.
    """
    # CASE-386 — namespace is required here; gate read on it directly.
    identity = require_current_identity()
    await check_namespace_permission(identity, namespace, "read")
    template = await TemplateService.get_template_raw(value=value, namespace=namespace)
    if not template:
        raise HTTPException(status_code=404, detail="Template not found")
    if refs == "portable":
        template = await template_with_portable_refs(template)
    return template


@router.get("/by-value/{value}/versions", response_model=TemplateListResponse)
async def get_template_versions(
    value: str,
    namespace: str | None = Query(default=None, description="Namespace to search in (omit for all accessible)"),
):
    """
    Get all versions of a template by value.

    Returns all versions sorted by version number (newest first).
    This allows viewing the full version history of a template.
    """
    # CASE-579 — always gate; see get_template_by_value above.
    identity = require_current_identity()
    ns_filter = await resolve_namespace_filter(identity, namespace)

    versions = await TemplateService.get_template_versions(value, ns_filter=ns_filter.query)
    if not versions:
        raise HTTPException(status_code=404, detail="Template not found")
    return TemplateListResponse(
        items=versions,
        total=len(versions),
        page=1,
        page_size=len(versions)
    )


@router.get("/by-value/{value}/versions/{version}", response_model=TemplateResponse)
async def get_template_by_value_and_version(
    value: str,
    version: int,
    namespace: str | None = Query(
        default=None,
        description="Namespace to disambiguate the value (omit to search all).",
    ),
    refs: str = _REFS_QUERY,
):
    """
    Get a specific version of a template.

    Args:
        value: Template value
        version: Version number
        namespace: Restrict to this namespace — a value is unique only within a
            namespace, so omitting it is ambiguous. Omit to search all.

    Returns the template with inheritance resolved.
    """
    try:
        template = await TemplateService.get_template_by_value_and_version(
            value, version, namespace=namespace
        )
    except TemplateUnresolvable as exc:
        raw = await TemplateService.get_template_by_value_and_version(
            value, version, resolve_inheritance=False, namespace=namespace
        )
        await _gate_unresolvable(exc, raw, "Template version not found")
    if not template:
        raise HTTPException(status_code=404, detail="Template version not found")
    # CASE-386 — gate read on the template's actual namespace.
    identity = require_current_identity()
    await check_readable(identity, template.namespace, "Template version not found")
    if refs == "portable":
        template = await template_with_portable_refs(template)
    return template


@router.get("/{template_id}/versions", response_model=TemplateListResponse)
async def get_template_versions_by_id(template_id: str):
    """
    Get all versions of a template by its template_id.

    A template_id is globally unique and stable across versions, so no namespace
    is needed — the cleanest call when the caller already holds the id. Returns
    all versions newest-first.
    """
    versions = await TemplateService.get_template_versions_by_id(template_id)
    if not versions:
        raise HTTPException(status_code=404, detail="Template not found")
    # CASE-386 — gate read on the template's namespace (all versions share it).
    identity = require_current_identity()
    await check_readable(identity, versions[0].namespace, "Template not found")
    return TemplateListResponse(
        items=versions,
        total=len(versions),
        page=1,
        page_size=len(versions),
    )


class _RegistryOutage:
    """One batch's remembered Registry outage.

    The Registry can go silent part-way through a batch, after the items before
    it were written and cannot be recalled. The outage is then reported on the
    item that met it and on every item after it, inside the 200: a
    whole-request 503 would promise nothing had been written and send a caller
    into a retry that re-applies the writes that landed. Remembering it also
    keeps the bound the 503 had — an outage is one answer per batch, not one
    timeout per remaining item.
    """

    def __init__(self) -> None:
        self.error: RegistryUnavailableError | None = None


async def _item_result(
    i: int, item_id: str, verb: str,
    op: Coroutine[Any, Any, BulkResultItem],
    registry: _RegistryOutage,
) -> BulkResultItem:
    """Await one bulk item's operation and turn a refusal or fault into that
    item's error. A refusal keeps its code; a Registry rejection is
    registry_error; an unexpected fault is internal_error (logged), never a
    500 that loses every other item's result. A Registry that does not answer
    is the batch's outage: this item and every one after it is refused with it
    (`registry_error`, `details.rule: registry_unavailable`), since the items
    before it are already committed. A 403/404 is the whole request's answer
    and propagates."""
    if registry.error is not None:
        op.close()  # the item is not attempted; drop the coroutine unstarted
        return BulkResultItem(
            index=i, status="error", id=item_id, **error_fields(registry.error),
        )
    try:
        return await op
    except ValueError as e:
        return BulkResultItem(index=i, status="error", id=item_id, **error_fields(e))
    except RegistryUnavailableError as e:
        registry.error = e
        return BulkResultItem(index=i, status="error", id=item_id, **error_fields(e))
    except RegistryError as e:
        return BulkResultItem(
            index=i, status="error", id=item_id,
            error=f"Registry error: {e!s}", error_code="registry_error",
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Template %s failed for %s", verb, item_id)
        return BulkResultItem(index=i, status="error", id=item_id, **error_fields(e))


@router.put("", response_model=BulkResponse)
async def update_templates(
    items: list[UpdateTemplateItem] = Body(...),
    namespace: str | None = Query(None, description="Namespace for synonym resolution"),
):
    """
    Update one or more templates by creating new versions.

    The template_id is stable across versions — updates create a new version
    document with the same template_id but incremented version number.

    A Registry that stops answering part-way is reported on that item and every
    one after it (`registry_error`, `details.rule: registry_unavailable`) inside
    the 200; the updates before it stand. A 503 from this route means nothing
    was written.
    """
    # A miss names each id as submitted, so a hidden template reads as unknown.
    submitted = SubmittedIds(items, "template_id")
    # A value several templates bear is answered per item as ambiguous.
    held = AmbiguousItems(
        items, await resolve_bulk_ids(
            items, "template_id", "template", namespace=namespace, bypass_cache=True,
        ),
    )
    items = held.items

    # CASE-386 — gate write on each template's actual namespace. One batched
    # lookup over all template_ids, then a per-item refusal (admin keys bypass
    # via superadmin).
    identity = require_current_identity()
    ids = [item.template_id for item in items if item.template_id]
    refused: dict[str, tuple[str, str]] = {}
    if ids:
        existing_docs = await Template.find({"template_id": {"$in": ids}}).to_list()
        id_to_namespace = {d.template_id: d.namespace for d in existing_docs}
        refused = await entity_write_refusals(identity, id_to_namespace, "Template not found")

    async def update_one(i: int, item: UpdateTemplateItem) -> BulkResultItem:
        # One the caller cannot see answers as an id that names nothing; one
        # it may only read is forbidden — per item, the rest proceed.
        if (refusal := refused.get(item.template_id)) is not None:
            return BulkResultItem(
                index=i, status="error", id=item.template_id,
                error=refusal[0], error_code=refusal[1],
            )
        result = await TemplateService.update_template(item.template_id, item)
        if not result:
            return BulkResultItem(index=i, status="error", id=item.template_id, error="Template not found", error_code="not_found")
        # A version event carries its consequences on this path too, not only
        # on create-as-upsert: same schema diff, same live documents, same
        # migration question. Advisory — None here means the description
        # failed, never the update.
        details = None
        if result.is_new_version:
            details = await TemplateService.version_event_details(
                result.template_id, result.version,
                result.previous_version, item.renames,
            )
        # "updated" means the template changed — a new version, or a reporting
        # change made in place (is_new_version false). A caller acting on a new
        # version (deactivating the previous one) reads is_new_version.
        return BulkResultItem(
            index=i,
            status="updated" if result.changed else "unchanged",
            id=result.template_id,
            value=result.value, version=result.version,
            is_new_version=result.is_new_version,
            details=details,
            warnings=result.warnings,
        )

    registry = _RegistryOutage()
    results = [
        await _item_result(i, item.template_id, "update", update_one(i, item), registry)
        for i, item in enumerate(items)
    ]
    return submitted.answer(held.answer(BulkResponse(
        results=results, total=len(items),
        succeeded=sum(1 for r in results if r.status != "error"),
        failed=sum(1 for r in results if r.status == "error"),
    )))


@router.get("/{template_id}/dependencies", response_model=TemplateDependencies)
async def get_template_dependencies(template_id: str, namespace: str | None = Query(None, description="Namespace for synonym resolution")):
    """
    Get dependencies of a template.

    Returns information about what depends on this template:
    - Templates that extend it
    - Documents that use it

    Use this to check before deactivating a template.
    """
    raw_id = template_id
    template_id = await resolve_or_404(template_id, "template", namespace=namespace, param_name="template_id")

    # CASE-386 — dependency metadata leaks existence + dependent names;
    # gate read on the template's actual namespace.
    identity = require_current_identity()
    miss = await miss_detail(
        raw_id, "template", namespace, f"Template {raw_id} not found", "template_id",
    )
    existing = await Template.find_one({"template_id": template_id})
    if existing is None:
        # A Registry entry with no template behind it answers as an id that
        # names nothing: the dependency check's own not-found would confirm
        # that this id was issued.
        raise HTTPException(status_code=404, detail=miss)
    await check_readable(identity, existing.namespace, miss)

    # The counts a deactivation is judged by span every namespace, so they go
    # only to a caller who may deactivate the template (write on its
    # namespace). Anyone else is told only of dependents in namespaces they
    # can read: a template of another tenant extending a shared one, or that
    # tenant's documents using it, are not theirs to count.
    permission = await resolve_permission(identity, existing.namespace)
    if permission == PERMISSION_UNAVAILABLE:
        raise HTTPException(
            status_code=503,
            detail="Could not check write access on the template's namespace: the Registry "
            "gave no permission answer; retry shortly",
        )
    # Names, for every caller, only of templates they can read, judged as
    # this door judges the template asked about. The service filters the
    # counted namespaces by this same predicate: the readable list below is a
    # cache of its own, and the two can disagree.
    async def visible(ns: str) -> bool:
        return await can_read(identity, ns)

    counted_in = (
        None if permission_sufficient(permission, "write")
        else await resolve_accessible_namespaces(identity)
    )
    try:
        return await DependencyService.check_template_dependencies(
            template_id, visible=visible, counted_in=counted_in,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e


@router.delete("", response_model=BulkResponse)
async def delete_templates(
    items: list[DeleteItem] = Body(...),
    namespace: str | None = Query(None, description="Namespace for synonym resolution"),
):
    """
    Soft-delete (deactivate) or hard-delete one or more templates.

    Soft-delete sets the template version's status to 'inactive'; set
    force=true per item to deactivate even if active documents use it.
    Hard-delete (hard_delete=true, namespace deletion_mode='full') removes
    the template permanently and is refused while any document row of any
    status references it, or when Document Store cannot confirm there is
    none; force does not apply to it. Templates that other templates extend
    cannot be deleted either way.

    A Registry that stops answering part-way is reported on that item and every
    one after it (`registry_error`, `details.rule: registry_unavailable`) inside
    the 200; the deletions before it stand. A 503 from this route means nothing
    was deleted.
    """
    # A miss names each id as submitted, so a hidden template reads as unknown.
    submitted = SubmittedIds(items, "id")
    # A value several templates bear is answered per item as ambiguous.
    held = AmbiguousItems(
        items, await resolve_bulk_ids(
            items, "id", "template", namespace=namespace, bypass_cache=True,
        ),
    )
    items = held.items

    # CASE-386 — gate write on each template's actual namespace (batched
    # lookup + per-id check; admin keys bypass via superadmin).
    identity = require_current_identity()
    ids = [item.id for item in items if item.id]
    refused: dict[str, tuple[str, str]] = {}
    if ids:
        existing_docs = await Template.find({"template_id": {"$in": ids}}).to_list()
        id_to_namespace = {d.template_id: d.namespace for d in existing_docs}
        refused = await entity_write_refusals(identity, id_to_namespace, "")

    async def delete_one(i: int, item: DeleteItem) -> BulkResultItem:
        # One the caller cannot see fails exactly as an unknown id does (the
        # dependency check's not-found); one it may only read is forbidden.
        if (refusal := refused.get(item.id)) is not None:
            if refusal[1] == "not_found":
                raise TemplateError(f"Template {item.id} not found", "not_found")
            return BulkResultItem(
                index=i, status="error", id=item.id,
                error=refusal[0], error_code=refusal[1],
            )
        # A soft-delete REQUIRES an explicit version. The old default
        # (version-less = deactivate the LATEST) was a foot-gun: right
        # after a version event the overwhelmingly common intent is
        # "retire the PREVIOUS version", and the default silently did
        # the opposite — once retiring a doc-bearing version and making
        # its namespace's archives unrestorable at the reporting gate.
        # A UI that loses the selected version in transit now gets this
        # loud error instead of retiring the wrong version. Hard-delete
        # without a version keeps its distinct, deliberate meaning:
        # remove ALL versions (namespace-teardown flows).
        if not item.hard_delete and item.version is None:
            version_rows = await Template.find(
                {"template_id": item.id}
            ).sort("version").to_list()
            # An unknown template falls through to the normal not-found
            # path — "version is required" would be nonsense there.
            if version_rows:
                listing = ", ".join(
                    f"v{t.version} ({getattr(t.status, 'value', t.status)})"
                    for t in version_rows
                )
                return BulkResultItem(
                    index=i, status="error", id=item.id,
                    error=(
                        "version is required to deactivate a template: a "
                        "version-less deactivate targeted the LATEST version, "
                        "which silently retires the wrong one right after a "
                        f"version event. This template's versions: {listing}. "
                        "Pass the version to retire. (hard_delete=true without "
                        "a version still means: remove all versions.)"
                    ),
                    error_code="invalid_request", details={"rule": "version_required"},
                )

        # Check dependencies
        deps = await DependencyService.check_template_dependencies(item.id)

        # Block if child templates exist
        if deps.child_template_count > 0:
            return BulkResultItem(
                index=i, status="error", id=item.id,
                error=f"Cannot deactivate: {deps.child_template_count} template(s) extend this template",
                error_code="invalid_state", details={"rule": "has_children"},
            )

        if item.hard_delete:
            # Hard-delete is irreversible and orphans every document row
            # that still carries this template_id, whatever its status.
            # So it refuses whenever such rows exist — `force` (which
            # means "deactivate anyway", a reversible act) does not apply
            # — and refuses when the count is unknown, never treating
            # "could not check" as "none".
            force_note = " force=true does not apply to hard-delete." if item.force else ""
            try:
                rows = await DependencyService.hard_delete_document_rows(item.id)
            except Exception as e:
                return BulkResultItem(
                    index=i, status="error", id=item.id,
                    error=(
                        "Hard-delete refused: cannot verify that no documents use this "
                        f"template ({e}).{force_note}"
                    ),
                    error_code="invalid_state", details={"rule": "documents_unverifiable"},
                )
            if rows > 0:
                return BulkResultItem(
                    index=i, status="error", id=item.id,
                    error=(
                        f"Hard-delete refused: {rows} document row(s) of any status, "
                        "across all versions, reference this template. Delete them first "
                        f"(hard_delete=true per document in this namespace).{force_note}"
                    ),
                    error_code="invalid_state", details={"rule": "has_documents"},
                )
        # Soft-delete: refused while active documents are on THIS version,
        # unless force. Documents on other versions do not depend on it.
        # A count Document Store cannot give refuses every delete, force
        # included: force means "even though documents use it", not "even
        # though nobody could check".
        else:
            assert item.version is not None  # required above for a soft delete
            try:
                on_version = await DependencyService.active_documents_on_version(
                    item.id, item.version,
                )
            except Exception as e:
                return BulkResultItem(
                    index=i, status="error", id=item.id,
                    error=(
                        "Deactivation refused: cannot establish how many documents "
                        f"use version {item.version} ({e})."
                    ),
                    error_code="invalid_state", details={"rule": "documents_unverifiable"},
                )
            if on_version > 0 and not item.force:
                return BulkResultItem(
                    index=i, status="error", id=item.id,
                    error=(
                        f"Version {item.version} has {on_version} active document(s). "
                        "Migrate them to another version (migrate_documents) or use "
                        "force=true to deactivate anyway."
                    ),
                    error_code="invalid_state",
                    details={
                        "rule": "has_documents", "version": item.version,
                        "document_count": on_version,
                    },
                )

        deleted = await TemplateService.delete_template(
            item.id, item.updated_by, version=item.version,
            hard_delete=item.hard_delete,
        )
        if not deleted:
            return BulkResultItem(index=i, status="error", id=item.id, error="Template not found", error_code="not_found")
        else:
            return BulkResultItem(index=i, status="deleted", id=item.id)

    registry = _RegistryOutage()
    results = [
        await _item_result(i, item.id, "delete", delete_one(i, item), registry)
        for i, item in enumerate(items)
    ]
    return submitted.answer(held.answer(BulkResponse(
        results=results, total=len(items),
        succeeded=sum(1 for r in results if r.status != "error"),
        failed=sum(1 for r in results if r.status == "error"),
    )))


@router.post("/{template_id}/validate", response_model=ValidateTemplateResponse)
async def validate_template(
    template_id: str,
    namespace: str | None = Query(None, description="Namespace for synonym resolution"),
    request: ValidateTemplateRequest = ValidateTemplateRequest()
):
    """
    Validate a template's references.

    Checks that:
    - terminology_ref fields point to existing terminologies in Def-Store
    - template_ref fields point to existing templates
    - extends points to an existing template
    """
    raw_id = template_id
    template_id = await resolve_or_404(template_id, "template", namespace=namespace, param_name="template_id")

    # CASE-386 — validating against a template exercises its semantics;
    # gate read on the template's actual namespace.
    identity = require_current_identity()
    existing = await Template.find_one({"template_id": template_id})
    # One the caller cannot see, and one with no template behind its Registry
    # entry, are treated alike.
    # Both are answered as for an id that names nothing: the resolution 404
    # of this request when ids resolve, else the not_found validation. That
    # validation names the id as submitted: an unknown ns:VALUE passes through
    # resolution unchanged, so naming the resolved id would give a hidden
    # template's canonical id away.
    if existing is None or not await can_read(identity, existing.namespace):
        if (miss := await resolution_miss(raw_id, "template", namespace, "template_id")) is not None:
            raise miss
        return TemplateService.template_not_found_validation(raw_id)

    return await TemplateService.validate_template(
        template_id=template_id,
        check_terminologies=request.check_terminologies,
        check_templates=request.check_templates
    )


@router.post("/{template_id}/activate", response_model=ActivateTemplateResponse)
async def activate_template(
    template_id: str,
    namespace: str = Query(..., description="Namespace for the template"),
    dry_run: bool = Query(default=False, description="Preview activation without making changes")
):
    """
    Activate a draft template.

    Validates all references and transitions the template from draft to active.
    If the template references other draft templates, those are activated too
    (cascading activation). All-or-nothing: if any template in the set fails
    validation, none are activated.

    Use dry_run=true to preview what would be activated without making changes.
    """
    identity = require_current_identity()
    await check_namespace_permission(identity, namespace, "write")

    raw_id = template_id
    template_id = await resolve_or_404(template_id, "template", namespace, param_name="template_id")

    # A Registry entry with no template behind it answers as an id that names
    # nothing: the service refuses with 400, which would confirm that this id
    # was issued.
    if await Template.find_one({"template_id": template_id}) is None:
        raise HTTPException(status_code=404, detail=await miss_detail(
            raw_id, "template", namespace, f"Template '{raw_id}' not found", "template_id",
        ))
    # Write on the template's own namespace too, as every other write by id:
    # a canonical id names a template wherever it lives.
    await _require_write_on_template(template_id, raw_id, namespace)

    try:
        return await TemplateService.activate_template(
            template_id=template_id,
            namespace=namespace,
            dry_run=dry_run
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


async def _require_write_on_template(template_id: str, raw_id: str, namespace: str) -> None:
    """Write on the namespace the template itself lives in.

    The ``namespace`` a caller passes only resolves a synonym; a canonical id
    names one template wherever it lives. So the gate is the template row's own
    namespace, not the parameter, or a key with write on one namespace could
    change another namespace's template by naming its id. A template the caller
    cannot see answers with the text of an id that names nothing
    (unresolved_detail), so the answer does not confirm that it exists.
    """
    hidden = HTTPException(
        status_code=404,
        detail=await unresolved_detail(raw_id, "template", namespace, param_name="template_id"),
    )
    row = await Template.find_one({"template_id": template_id})
    if row is None:
        raise hidden
    try:
        await check_namespace_permission(require_current_identity(), row.namespace, "write")
    except HTTPException as exc:
        if exc.status_code == 404:
            raise hidden from None
        raise


@router.post("/{template_id}/reactivate", response_model=TemplateReactivateResponse)
async def reactivate_template(
    template_id: str,
    namespace: str = Query(..., description="Namespace for the template"),
    version: int = Query(..., description="The inactive version to reactivate"),
):
    """
    Reactivate a soft-deleted (inactive) template version.

    The symmetric inverse of deactivate: restores a specific
    inactive version to active so documents pinned to it can be updated
    again. `version` is required — reactivate targets a known frozen version,
    there is no "latest" default (and `/activate` is draft-only, so it cannot
    address an inactive version). Idempotent on an already-active version;
    a draft version is rejected (use `/activate`).
    """
    raw_id = template_id
    template_id = await resolve_or_404(template_id, "template", namespace, param_name="template_id")
    await _require_write_on_template(template_id, raw_id, namespace)

    try:
        return await TemplateService.reactivate_template(
            template_id=template_id,
            version=version,
        )
    except TemplateError as e:
        # A Registry that refused to record the revival is a Registry fault,
        # answered as this route answers every other one; nothing was written.
        status = 502 if e.code == "registry_error" else 400
        raise HTTPException(status_code=status, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.post("/{template_id}/cascade", response_model=CascadeResponse)
async def cascade_template(template_id: str, namespace: str | None = Query(None, description="Namespace for synonym resolution")):
    """
    Cascade a parent template update to all child templates.

    After updating a parent template (which creates a new version), child
    templates still extend the old version. This endpoint creates new versions
    of all direct children that extend the new parent version.

    Only the `extends` pointer is updated — child-specific fields are preserved.
    """
    raw_id = template_id
    template_id = await resolve_or_404(template_id, "template", namespace=namespace, param_name="template_id")

    # CASE-386 — cascade mutates child templates; gate write on the
    # parent template's actual namespace.
    identity = require_current_identity()
    not_found = await miss_detail(
        raw_id, "template", namespace, f"Template '{raw_id}' not found", "template_id",
    )
    existing = await Template.find_one({"template_id": template_id})
    if existing is None:
        # A Registry entry with no template behind it answers as an id that
        # names nothing, and is refused here rather than by the service — the
        # write check below would otherwise be skipped on its way past.
        raise HTTPException(status_code=404, detail=not_found)
    await check_entity_permission(identity, existing.namespace, "write", not_found)

    try:
        return await TemplateService.cascade_to_children(template_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except RegistryError as e:
        raise HTTPException(status_code=502, detail=f"Registry error: {e!s}") from e


@router.post("/{template_id}/endpoints", response_model=TemplateResponse)
async def add_edge_type_endpoints(
    template_id: str,
    request: AddEndpointsRequest,
    namespace: str = Query(..., description="Namespace for the edge type"),
):
    """
    Additively widen an edge type's allowed endpoint set.

    Adds source/target endpoint template(s) to the latest active version of a
    relationship template IN PLACE, preserving every existing edge. Earlier
    versions keep the endpoints they were declared with: a document pinned to
    one validates against that version's declaration. Additive-only — it never removes
    (endpoints are append-only); each new endpoint must be a real template;
    idempotent. The frozen-endpoints invariant becomes "no in-place removal",
    not "no change" (see PoNIF #7). No reindex / reporting migration — the
    relationship indexes and reporting columns are generic.
    """
    raw_id = template_id
    template_id = await resolve_or_404(template_id, "template", namespace, param_name="template_id")
    await _require_write_on_template(template_id, raw_id, namespace)

    try:
        return await TemplateService.add_edge_type_endpoints(
            template_id=template_id,
            add_source_templates=request.add_source_templates,
            add_target_templates=request.add_target_templates,
            namespace=namespace,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


async def _readable_only(identity: UserIdentity, templates: list[Template]) -> list[Template]:
    """The templates in namespaces the caller can read.

    Each namespace is judged by can_read, the check these two doors already
    apply to the template asked about, so the names rest on the same source as
    that gate. can_read reads a namespace whatever its status: archiving stops
    new entries and hides nothing, so an archived namespace still reads, while
    one locked for deletion does not. The distinct namespaces are asked once
    each, and asked at once.

    Status is not what separates this from the accessible-namespaces list,
    which names the readable namespaces, archived ones included (registry
    api/grants.py). The two are separate 30s caches (wip_auth.permissions), and
    can_read is the source the gate above already uses."""
    namespaces = list(dict.fromkeys(t.namespace for t in templates))
    answers = await asyncio.gather(*(can_read(identity, ns) for ns in namespaces))
    readable = {ns for ns, admitted in zip(namespaces, answers, strict=True) if admitted}
    return [t for t in templates if t.namespace in readable]


@router.get("/{template_id}/children", response_model=TemplateListResponse)
async def get_template_children(template_id: str, namespace: str | None = Query(None, description="Namespace for synonym resolution")):
    """
    Get templates that directly extend this template.
    """
    raw_id = template_id
    template_id = await resolve_or_404(template_id, "template", namespace=namespace, param_name="template_id")
    # CASE-386 — child listing confirms existence cross-namespace; gate read.
    identity = require_current_identity()
    existing = await Template.find_one({"template_id": template_id})
    # One the caller cannot see, and one with no template behind its Registry
    # entry, answer as an id that names nothing: the resolution 404 of this
    # request when ids resolve, else an empty list.
    if existing is None or not await can_read(identity, existing.namespace):
        if (miss := await resolution_miss(raw_id, "template", namespace, "template_id")) is not None:
            raise miss
        return TemplateListResponse(items=[], total=0, page=1, page_size=0)
    # A child in a namespace the caller cannot read is not theirs to see,
    # though it extends a template they can.
    children = await _readable_only(identity, await InheritanceService.get_children(template_id))
    templates = [TemplateService._to_template_response(t) for t in children]
    return TemplateListResponse(
        items=templates,
        total=len(templates),
        page=1,
        page_size=len(templates)
    )


@router.get("/{template_id}/descendants", response_model=TemplateListResponse)
async def get_template_descendants(template_id: str, namespace: str | None = Query(None, description="Namespace for synonym resolution")):
    """
    Get all templates that extend this template (directly or indirectly).
    """
    raw_id = template_id
    template_id = await resolve_or_404(template_id, "template", namespace=namespace, param_name="template_id")
    # CASE-386 — descendant listing confirms existence cross-namespace; gate read.
    identity = require_current_identity()
    existing = await Template.find_one({"template_id": template_id})
    # One the caller cannot see, and one with no template behind its Registry
    # entry, answer as an id that names nothing: the resolution 404 of this
    # request when ids resolve, else an empty list.
    if existing is None or not await can_read(identity, existing.namespace):
        if (miss := await resolution_miss(raw_id, "template", namespace, "template_id")) is not None:
            raise miss
        return TemplateListResponse(items=[], total=0, page=1, page_size=0)
    # The whole subtree is walked, so a readable template below one the caller
    # cannot read is still found; only readable templates are returned.
    descendants = await _readable_only(
        identity, await InheritanceService.get_descendants(template_id),
    )
    templates = [TemplateService._to_template_response(t) for t in descendants]
    return TemplateListResponse(
        items=templates,
        total=len(templates),
        page=1,
        page_size=len(templates)
    )
