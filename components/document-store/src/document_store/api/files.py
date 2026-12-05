"""File API endpoints for binary file storage."""

import asyncio
import json
import logging
import math
from typing import Any, Literal

from beanie.odm.enums import SortDirection
from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from wip_auth import (
    PRIVILEGED_GROUPS,
    UserIdentity,
    check_entity_permission,
    check_namespace_permission,
    is_superadmin,
    resolve_accessible_namespaces,
    resolve_namespace_filter,
)
from wip_auth.fastapi_helpers import (
    AmbiguousItems,
    SubmittedIds,
    miss_detail,
    resolve_bulk_ids,
    resolve_or_404,
)
from wip_auth.registry_client import DependencyUnavailableError

from ..models.api_models import (
    MAX_BULK_ITEMS,
    BulkResponse,
    BulkResultItem,
    DeleteItem,
    FileDownloadResponse,
    FileIntegrityResponse,
    FileListResponse,
    FileResponse,
    FileUploadMetadata,
    ReactivateFileItem,
    StrictModel,
    UpdateFileItem,
)
from ..models.file import FileStatus
from ..models.numbers import refuse_unstorable_numbers
from ..services.errors import error_fields
from ..services.file_service import FileServiceError, get_file_service
from ..services.file_storage_client import (
    FileStorageError,
    FileStorageNotFoundError,
    FileStorageUnavailableError,
    get_file_storage_client,
    is_file_storage_enabled,
)
from ..services.file_validation import content_disposition
from ..services.nats_client import get_throttle_delay
from ..services.registry_client import RegistryClient, get_registry_client
from .auth import check_readable, require_api_key, require_groups, write_refusals
from .uploads import read_upload

logger = logging.getLogger(__name__)


class FileDocumentRef(BaseModel):
    """A document that references a file."""
    document_id: str
    template_id: str
    template_value: str | None = None
    field_path: str
    status: str
    created_at: str | None = None


class FileDocumentsResponse(BaseModel):
    """Paginated list of documents referencing a file."""
    items: list[FileDocumentRef] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = 10
    pages: int = 1

# Authentication at router level: router dependencies run before the
# per-route require_file_storage check, so a caller without credentials is
# refused before learning anything about storage availability. Each handler
# still takes the identity as a parameter; FastAPI resolves the shared
# dependency once per request.
router = APIRouter(
    prefix="/files", tags=["Files"], dependencies=[Depends(require_api_key)]
)


# What one item of a bulk file write can fail with and still be answered per
# item: a refusal, or a service it needs not answering (the Registry
# resolving a template, the object store). Earlier items are already written,
# so an outage is reported on the item it hit, never as a whole-request error.
_ITEM_FAILURES: tuple[type[BaseException], ...] = (
    FileServiceError, DependencyUnavailableError, FileStorageUnavailableError,
)


def _file_error_status(e: FileServiceError) -> int:
    """The HTTP status a single-item file route answers a FileServiceError with.

    Dependency outages are 503 (retry); a Registry that answered but refused
    is 502; a state the file is in that forbids the operation is 409; a fault
    on this side is 500. Anything else is a refusal of the request: 400.
    """
    rule = (e.details or {}).get("rule")
    if rule in ("storage_disabled", "registry_unavailable"):
        return 503
    if rule == "storage_refused":
        return 502  # the object store answered, and refused
    return {"registry_error": 502, "invalid_state": 409, "internal_error": 500}.get(e.code, 400)


def require_file_storage():
    """Dependency to ensure file storage is enabled."""
    if not is_file_storage_enabled():
        raise HTTPException(
            status_code=503,
            detail="File storage is not enabled. Set WIP_FILE_STORAGE_ENABLED=true to enable."
        )


# How deep the store takes a custom depends on the shape of its nesting: a
# custom that is one container kind throughout is stored to 178 levels, but a
# list-heavy mix of the two is refused once it reaches 90 (measured on
# mongo:7, which the test containers and the deploy stack run). The upload's
# bytes are stored before the File document is inserted, so a custom the
# store would refuse is answered here, before any upload, once it nests
# deeper than the shallowest depth measured across the shapes: 89 levels.
MAX_CUSTOM_DEPTH = 89


def _custom_nests_too_deeply(value: Any) -> bool:
    """Whether value nests deeper than MAX_CUSTOM_DEPTH levels — container
    levels only; a scalar is not a document. Walked with an explicit stack:
    a walk recursive in Python would meet the interpreter's recursion limit
    long before the store's bound."""
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        node, level = stack.pop()
        if not isinstance(node, dict | list):
            continue
        if level > MAX_CUSTOM_DEPTH:
            return True
        children = node.values() if isinstance(node, dict) else node
        stack.extend((child, level + 1) for child in children)
    return False


def _parse_custom(custom: str | None) -> dict[str, Any]:
    """The upload's custom metadata: a JSON object, or 422."""
    if custom is None or not custom.strip():
        return {}
    # Nesting deeper than the interpreter's recursion limit, in the decoder,
    # is refused like any other malformed custom instead of failing as a
    # server error; the store's own bound is checked before the number check
    # walks the value, so it never meets the limit either.
    try:
        value = json.loads(custom)
        if not isinstance(value, dict):
            raise HTTPException(status_code=422, detail="custom must be a JSON object")
        if _custom_nests_too_deeply(value):
            raise HTTPException(status_code=422, detail="custom is nested too deeply")
        return refuse_unstorable_numbers(value, "custom")
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=422, detail=f"custom is not valid JSON: {e}") from None
    except RecursionError:
        raise HTTPException(status_code=422, detail="custom is nested too deeply") from None
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from None


@router.post(
    "",
    response_model=FileResponse,
    summary="Upload a file",
    description="""
Upload a file to storage.

The file receives a unique ID from the Registry and is stored in the object store.
Initially the file has status 'orphan' until it's referenced by a document.

Metadata can be provided as form fields:
- description: Human-readable description
- tags: Comma-separated tags (e.g., "invoice,2024,important")
- category: Classification category
- custom: A JSON object of custom metadata fields (e.g. {"source": "scanner"})
- allowed_templates: Comma-separated templates whose documents may use this file. Each names a
  template (value, NS:VALUE, id or synonym) and is stored as its canonical id; one that names no
  template is refused (400).
    """,
    dependencies=[Depends(require_file_storage)]
)
async def upload_file(
    file: UploadFile = File(..., description="The file to upload"),
    namespace: str = Form(..., description="Namespace for the file"),
    file_id: str | None = Form(None, description="Pre-assigned file ID (for restore/migration)"),
    description: str | None = Form(None, description="File description"),
    tags: str | None = Form(None, description="Comma-separated tags"),
    category: str | None = Form(None, description="Classification category"),
    allowed_templates: str | None = Form(
        None, description="Comma-separated templates (value, NS:VALUE, id or synonym), stored as ids",
    ),
    custom: str | None = Form(None, description="Custom metadata fields as a JSON object"),
    identity: UserIdentity = Depends(require_api_key)
):
    """Upload a file to storage."""
    await check_namespace_permission(identity, namespace, "write")

    service = get_file_service()

    # Read file content with size limit to prevent OOM on resource-constrained devices
    content: bytes = await read_upload(file)
    if not content:
        raise HTTPException(status_code=400, detail="Empty file")

    # The declared content type against the allowlist, and the name the file
    # will be stored under against the extension blocklist (H5). The bytes are
    # not inspected: this is name and type hygiene, not malware scanning.
    from ..services.file_validation import validate_upload_content_type
    validate_upload_content_type(file.content_type or "application/octet-stream", file.filename or "unnamed")

    # Parse metadata from form fields
    metadata = FileUploadMetadata(
        description=description,
        tags=[t.strip() for t in tags.split(",")] if tags else [],
        category=category,
        custom=_parse_custom(custom),
        allowed_templates=[t.strip() for t in allowed_templates.split(",")] if allowed_templates else None,
    )

    try:
        result = await service.upload_file(
            content=content,
            filename=file.filename or "unnamed",
            content_type=file.content_type or "application/octet-stream",
            metadata=metadata,
            namespace=namespace,
            file_id=file_id,
        )
        await asyncio.sleep(get_throttle_delay())
        return result
    except FileServiceError as e:
        if (e.details or {}).get("rule") == "restriction_mismatch":
            # The refusal names its rule, so a caller can tell it from
            # another 409 and reuse the stored file it names.
            raise HTTPException(
                status_code=_file_error_status(e),
                detail={"message": str(e), "error_code": e.code, "details": e.details},
            ) from e
        raise HTTPException(status_code=_file_error_status(e), detail=str(e)) from e


@router.get(
    "",
    response_model=FileListResponse,
    summary="List files",
    description="List files with optional filtering and pagination.",
    dependencies=[Depends(require_file_storage)]
)
async def list_files(
    namespace: str | None = Query(default=None, description="Namespace (omit for all accessible)"),
    status: FileStatus | None = Query(None, description="Filter by status"),
    content_type: str | None = Query(None, description="Filter by MIME type (e.g., 'image/*')"),
    category: str | None = Query(None, description="Filter by category"),
    tags: str | None = Query(None, description="Comma-separated tags (all must match)"),
    uploaded_by: str | None = Query(None, description="Filter by uploader"),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=1000, description="Items per page (max 1000)"),
    sort_by: Literal["uploaded_at", "filename", "content_type", "size"] | None = Query(None, description="Sort field: uploaded_at, filename, content_type, size"),
    sort_order: Literal["asc", "desc"] | None = Query(None, description="Sort direction: asc or desc"),
    identity: UserIdentity = Depends(require_api_key)
):
    """List files with pagination."""
    ns_filter = await resolve_namespace_filter(identity, namespace)

    service = get_file_service()

    tag_list = [t.strip() for t in tags.split(",")] if tags else None

    return await service.list_files(
        status=status,
        content_type=content_type,
        category=category,
        tags=tag_list,
        uploaded_by=uploaded_by,
        page=page,
        page_size=page_size,
        ns_filter=ns_filter.query,
        sort_by=sort_by,
        sort_order=sort_order,
    )


@router.get(
    "/{file_id}",
    response_model=FileResponse,
    summary="Get file metadata",
    description="Retrieve file metadata by its unique ID.",
    dependencies=[Depends(require_file_storage)]
)
async def get_file(
    file_id: str,
    namespace: str | None = Query(None, description="Namespace for synonym resolution"),
    identity: UserIdentity = Depends(require_api_key)
):
    """Get file metadata by ID."""
    raw_file_id = file_id
    file_id = await resolve_or_404(file_id, "file", namespace=namespace, param_name="file_id")

    service = get_file_service()
    file_response = await service.get_file(file_id)

    # A Registry entry with no file record behind it answers as an id that
    # names nothing, as does one in a namespace the caller cannot see.
    missing = await miss_detail(raw_file_id, "file", namespace, "File not found", "file_id")
    if not file_response:
        raise HTTPException(status_code=404, detail=missing)

    # The namespace of the record just read: one read, and the check always
    # runs (a second read could miss a file hard-deleted in between and skip it).
    await check_readable(identity, file_response.namespace, missing)
    return file_response


@router.get(
    "/{file_id}/download",
    response_model=FileDownloadResponse,
    summary="Get download URL",
    description="""
Get a pre-signed URL for direct file download.

The URL is valid for the specified duration (default: 1 hour).
Use this for browser downloads or when sharing files externally.
    """,
    dependencies=[Depends(require_file_storage)]
)
async def get_download_url(
    file_id: str,
    namespace: str | None = Query(None, description="Namespace for synonym resolution"),
    expires_in: int = Query(3600, ge=60, le=86400, description="URL expiration in seconds (1 min to 24 hours)"),
    identity: UserIdentity = Depends(require_api_key)
):
    """Get a pre-signed download URL for a file."""
    raw_file_id = file_id
    file_id = await resolve_or_404(file_id, "file", namespace=namespace, param_name="file_id")

    service = get_file_service()

    # Check namespace permission before generating presigned URL
    from ..models.file import File as FileModel
    missing = await miss_detail(raw_file_id, "file", namespace, "File not found", "file_id")
    file_doc = await FileModel.find_one({"file_id": file_id})
    if file_doc is None:
        # A Registry entry with no file record behind it answers as an id that
        # names nothing.
        raise HTTPException(status_code=404, detail=missing)
    await check_readable(identity, file_doc.namespace, missing)

    try:
        response = await service.get_download_url(file_id, expires_in)
        if not response:
            raise HTTPException(status_code=404, detail="File not found")
        return response
    except FileServiceError as e:
        raise HTTPException(status_code=_file_error_status(e), detail=str(e)) from e


@router.get(
    "/{file_id}/content",
    summary="Download file content",
    description="Download the file content directly (streaming response).",
    dependencies=[Depends(require_file_storage)]
)
async def download_file_content(
    file_id: str,
    namespace: str | None = Query(None, description="Namespace for synonym resolution"),
    identity: UserIdentity = Depends(require_api_key)
):
    """Download file content directly, streamed from storage."""
    raw_file_id = file_id
    file_id = await resolve_or_404(file_id, "file", namespace=namespace, param_name="file_id")

    from ..models.file import File as FileModel
    from ..models.file import FileStatus

    # Quick metadata lookup (no file content loaded yet)
    missing = await miss_detail(raw_file_id, "file", namespace, "File not found", "file_id")
    file_doc = await FileModel.find_one({"file_id": file_id})
    if file_doc is None:
        # A Registry entry with no file record behind it answers as an id that
        # names nothing.
        raise HTTPException(status_code=404, detail=missing)

    # Readability first: a caller who cannot read the namespace gets the
    # same answer as for an id that names nothing, whatever the file's state.
    await check_readable(identity, file_doc.namespace, missing)

    if file_doc.status == FileStatus.INACTIVE:
        raise HTTPException(status_code=409, detail="File has been deleted")

    # Stream chunks directly from the object store → browser (no full buffering).
    # The first chunk is read before the response starts: once the status line
    # is sent, a storage failure can only cut the stream, never become a 503.
    # An unreachable store propagates to the app's 503 handler from here.
    stream = get_file_storage_client().download_stream(file_doc.storage_key)
    try:
        first_chunk = await stream.__anext__()
    except StopAsyncIteration:
        first_chunk = b""
    except FileStorageError as e:
        raise HTTPException(status_code=500, detail=str(e)) from e

    async def _body():
        if first_chunk:
            yield first_chunk
        async for chunk in stream:
            yield chunk

    return StreamingResponse(
        _body(),
        media_type=file_doc.content_type,
        headers={
            "Content-Disposition": content_disposition(file_doc.filename),
            "Content-Length": str(file_doc.size_bytes),
        }
    )


@router.patch(
    "",
    response_model=BulkResponse,
    summary="Update file metadata",
    description="Update metadata for one or more files (description, tags, category, etc.).",
    dependencies=[Depends(require_file_storage)]
)
async def update_files_metadata(
    items: list[UpdateFileItem] = Body(..., max_length=MAX_BULK_ITEMS),
    namespace: str | None = Query(None, description="Namespace for synonym resolution"),
    identity: UserIdentity = Depends(require_api_key)
):
    """Update metadata for one or more files."""
    # A value several files bear is answered per item as ambiguous.
    # A miss names each id as submitted, so a hidden file reads as unknown.
    submitted = SubmittedIds(items, "file_id")
    held = AmbiguousItems(items, await resolve_bulk_ids(
        items, "file_id", "file", namespace=namespace, bypass_cache=True
    ))
    items = held.items

    from ..models.file import File as FileModel
    service = get_file_service()
    file_docs = [await FileModel.find_one({"file_id": item.file_id}) for item in items]
    refusals = await write_refusals(
        identity, {doc.namespace for doc in file_docs if doc}, "File not found"
    )
    results = []
    for i, (item, file_doc) in enumerate(zip(items, file_docs, strict=True)):
        try:
            if not file_doc:
                results.append(BulkResultItem(index=i, status="error", id=item.file_id, error="File not found", error_code="not_found"))
                continue
            if file_doc.namespace in refusals:
                error, code = refusals[file_doc.namespace]
                results.append(BulkResultItem(index=i, status="error", id=item.file_id, error=error, error_code=code))
                continue
            response = await service.update_metadata(item.file_id, item)
            if not response:
                results.append(BulkResultItem(index=i, status="error", id=item.file_id, error="File not found", error_code="not_found"))
            else:
                results.append(BulkResultItem(index=i, status="updated", id=item.file_id))
        except _ITEM_FAILURES as e:
            results.append(BulkResultItem(index=i, status="error", id=item.file_id, **error_fields(e)))
    await asyncio.sleep(get_throttle_delay())
    return submitted.answer(held.answer(BulkResponse(
        results=results, total=len(items),
        succeeded=sum(1 for r in results if r.status != "error"),
        failed=sum(1 for r in results if r.status == "error"),
    )))


@router.delete(
    "",
    response_model=BulkResponse,
    summary="Soft-delete files",
    description="Soft-delete one or more files by setting their status to inactive. "
                "Set force=true per item to delete even if referenced by documents.",
    dependencies=[Depends(require_file_storage)]
)
async def delete_files(
    items: list[DeleteItem] = Body(..., max_length=MAX_BULK_ITEMS),
    namespace: str | None = Query(None, description="Namespace for synonym resolution"),
    identity: UserIdentity = Depends(require_api_key)
):
    """Soft-delete one or more files."""
    # A value several files bear is answered per item as ambiguous.
    # A miss names each id as submitted, so a hidden file reads as unknown.
    submitted = SubmittedIds(items, "id")
    held = AmbiguousItems(items, await resolve_bulk_ids(
        items, "id", "file", namespace=namespace, bypass_cache=True
    ))
    items = held.items

    from ..models.file import File as FileModel
    service = get_file_service()
    file_docs = [await FileModel.find_one({"file_id": item.id}) for item in items]
    refusals = await write_refusals(
        identity, {doc.namespace for doc in file_docs if doc}, "File not found"
    )
    results = []
    for i, (item, file_doc) in enumerate(zip(items, file_docs, strict=True)):
        try:
            if not file_doc:
                results.append(BulkResultItem(index=i, status="error", id=item.id, error="File not found", error_code="not_found"))
                continue
            if file_doc.namespace in refusals:
                error, code = refusals[file_doc.namespace]
                results.append(BulkResultItem(index=i, status="error", id=item.id, error=error, error_code=code))
                continue
            success = await service.delete_file(item.id, force=item.force)
            if not success:
                results.append(BulkResultItem(index=i, status="error", id=item.id, error="File not found", error_code="not_found"))
            else:
                results.append(BulkResultItem(index=i, status="deleted", id=item.id))
        except _ITEM_FAILURES as e:
            results.append(BulkResultItem(index=i, status="error", id=item.id, **error_fields(e)))
    await asyncio.sleep(get_throttle_delay())
    return submitted.answer(held.answer(BulkResponse(
        results=results, total=len(items),
        succeeded=sum(1 for r in results if r.status != "error"),
        failed=sum(1 for r in results if r.status == "error"),
    )))


@router.post(
    "/reactivate",
    response_model=BulkResponse,
    summary="Reactivate soft-deleted files",
    description="""
Bring soft-deleted files back without re-uploading them. A soft-deleted file is
retired, not gone: its record and its bytes are kept, and this returns it to
service under the same file_id.

Per item:
- `reactivated` — the file was inactive and is live again: `orphan`, or `active`
  when documents still reference it (a file deleted with force=true keeps its
  reference count).
- `unchanged` — the file was not inactive.
- error `not_found` — no such file, or one in a namespace the caller cannot read.
- error `forbidden` — the caller can read the file's namespace but not write it.
- error `invalid_state`, details.rule `storage_missing` — the object store no
  longer holds the file's bytes. Upload the same bytes again: an upload of a
  soft-deleted file's bytes revives it too, under the same file_id.
- error `dependency_unavailable` — the object store could not be reached.

During an outage the batch asks the store once: after the first item meets one,
the later inactive items report `dependency_unavailable` without being asked
again, so the request answers in about one timeout instead of one per item.
Other items — no such file, no read access, already live — keep their own
answer.
    """,
    dependencies=[Depends(require_file_storage)]
)
async def reactivate_files(
    items: list[ReactivateFileItem] = Body(..., max_length=MAX_BULK_ITEMS),
    namespace: str | None = Query(None, description="Namespace for synonym resolution"),
    identity: UserIdentity = Depends(require_api_key)
):
    """Reactivate one or more soft-deleted files."""
    # A value several files bear is answered per item as ambiguous.
    # A miss names each id as submitted, so a hidden file reads as unknown.
    submitted = SubmittedIds(items, "id")
    held = AmbiguousItems(items, await resolve_bulk_ids(
        items, "id", "file", namespace=namespace, bypass_cache=True
    ))
    items = held.items

    from ..models.file import File as FileModel
    service = get_file_service()
    file_docs = [await FileModel.find_one({"file_id": item.id}) for item in items]
    refusals = await write_refusals(
        identity, {doc.namespace for doc in file_docs if doc}, "File not found"
    )
    results = []
    # A reactivate reaches the object store only for an inactive file, so an
    # unreachable store is met once per inactive item: each call waits out the
    # whole connect-and-retry budget, and a full batch would answer hours after
    # its caller gave up. The first outage is carried to the later inactive
    # items instead of asking again. Items the store plays no part in (missing,
    # unreadable, already live) keep their own answer.
    outage: FileStorageUnavailableError | None = None
    for i, (item, file_doc) in enumerate(zip(items, file_docs, strict=True)):
        try:
            if not file_doc:
                results.append(BulkResultItem(index=i, status="error", id=item.id, error="File not found", error_code="not_found"))
                continue
            if file_doc.namespace in refusals:
                error, code = refusals[file_doc.namespace]
                results.append(BulkResultItem(index=i, status="error", id=item.id, error=error, error_code=code))
                continue
            if outage is not None and file_doc.status == FileStatus.INACTIVE:
                results.append(BulkResultItem(index=i, status="error", id=item.id, **error_fields(outage)))
                continue
            outcome = await service.reactivate_file(item.id)
            if outcome is None:
                results.append(BulkResultItem(index=i, status="error", id=item.id, error="File not found", error_code="not_found"))
                continue
            _doc, reactivated = outcome
            results.append(BulkResultItem(
                index=i, status="reactivated" if reactivated else "unchanged", id=item.id,
            ))
        except _ITEM_FAILURES as e:
            if isinstance(e, FileStorageUnavailableError):
                outage = e
            results.append(BulkResultItem(index=i, status="error", id=item.id, **error_fields(e)))
    await asyncio.sleep(get_throttle_delay())
    return submitted.answer(held.answer(BulkResponse(
        results=results, total=len(items),
        succeeded=sum(1 for r in results if r.status != "error"),
        failed=sum(1 for r in results if r.status == "error"),
    )))


@router.get(
    "/{file_id}/documents",
    response_model=FileDocumentsResponse,
    summary="List documents referencing this file",
    description="""
Find all active documents that reference a specific file.

Uses the file_references index for efficient lookup.
    """,
    dependencies=[Depends(require_file_storage)]
)
async def get_file_documents(
    file_id: str,
    namespace: str | None = Query(None, description="Namespace for synonym resolution"),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=1000, description="Items per page (max 1000)"),
    identity: UserIdentity = Depends(require_api_key)
):
    """List documents that reference this file."""
    raw_file_id = file_id
    file_id = await resolve_or_404(file_id, "file", namespace=namespace, param_name="file_id")

    from ..models.document import Document as DocumentModel
    from ..models.file import File as FileModel

    # Verify file exists and check namespace permission
    missing = await miss_detail(raw_file_id, "file", namespace, "File not found", "file_id")
    file_doc = await FileModel.find_one({"file_id": file_id})
    if file_doc is None:
        # A Registry entry with no file record behind it answers as an id that
        # names nothing.
        raise HTTPException(status_code=404, detail=missing)

    await check_readable(identity, file_doc.namespace, missing)

    # Query documents with this file_id in file_references. A document in
    # another namespace may reference the file; list only those the caller
    # can read.
    query: dict[str, Any] = {
        "file_references.file_id": file_id,
        "status": "active",
    }
    query["namespace"] = {"$in": await resolve_accessible_namespaces(identity)}

    total = await DocumentModel.find(query).count()
    skip = (page - 1) * page_size
    docs = await DocumentModel.find(query).skip(skip).limit(page_size).sort(
        [("created_at", SortDirection.DESCENDING)]
    ).to_list()

    items = []
    for doc in docs:
        # Find the field_path(s) referencing this file
        field_paths = []
        for ref in (doc.file_references or []):
            if ref.get("file_id") == file_id:
                field_paths.append(ref.get("field_path", "unknown"))

        items.append(FileDocumentRef(
            document_id=doc.document_id,
            template_id=doc.template_id,
            template_value=doc.template_value,
            field_path=", ".join(field_paths) if field_paths else "unknown",
            status=doc.status.value if hasattr(doc.status, 'value') else doc.status,
            created_at=doc.created_at.isoformat() if doc.created_at else None,
        ))

    return FileDocumentsResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        pages=math.ceil(total / page_size) if total > 0 else 0,
    )


@router.delete(
    "/{file_id}/hard",
    summary="Hard-delete file",
    description="""
Permanently delete a file from storage and database.

Only works on files with status 'inactive'. Use soft-delete first. Refused
with 409 while the file is not inactive, or while a document still references
it (the documents are named). Refused with 502 when the object store refuses
to delete the bytes: the file record is kept, still inactive, and nothing is
reported as deleted.
    """,
    dependencies=[Depends(require_file_storage)]
)
async def hard_delete_file(
    file_id: str,
    namespace: str | None = Query(None, description="Namespace for synonym resolution"),
    identity: UserIdentity = Depends(require_api_key)
):
    """Permanently delete a file."""
    raw_file_id = file_id
    file_id = await resolve_or_404(file_id, "file", namespace=namespace, param_name="file_id")

    service = get_file_service()

    missing = await miss_detail(raw_file_id, "file", namespace, "File not found", "file_id")
    # Check namespace permission — hard delete requires admin
    from ..models.file import File as FileModel
    file_doc = await FileModel.find_one({"file_id": file_id})
    if file_doc is None:
        # A Registry entry with no file record behind it answers as an id that
        # names nothing, and is refused before the delete rather than by the
        # service — the admin check below would otherwise be skipped on its way
        # past.
        raise HTTPException(status_code=404, detail=missing)
    await check_entity_permission(identity, file_doc.namespace, "admin", missing)

    try:
        success = await service.hard_delete_file(file_id)
        if not success:
            raise HTTPException(status_code=404, detail="File not found")
        return {"status": "permanently_deleted", "file_id": file_id}
    except FileServiceError as e:
        raise HTTPException(status_code=_file_error_status(e), detail=str(e)) from e


class StorageDeleteRequest(StrictModel):
    """Stored objects to remove for a namespace that is being deleted."""

    namespace: str = Field(..., min_length=1, description="Namespace being deleted")
    journal_id: str = Field(
        ...,
        min_length=1,
        description="The id of the running deletion journal this request comes from, "
        "as the Registry serves it on deletion-status",
    )
    step_order: int = Field(
        ...,
        ge=1,
        description="The order of the file-storage step, in that journal, whose keys "
        "these are",
    )
    storage_keys: list[str] = Field(
        ...,
        max_length=1000,
        description="Storage keys recorded in the namespace's deletion journal",
    )


async def _recorded_step_keys(
    registry: RegistryClient, journal: dict[str, Any], request: StorageDeleteRequest
) -> set[str]:
    """The keys the running deletion's journal recorded for the step that sent
    a delete.

    A delete is bound to its deletion: the journal named in the request must be
    the running one, the step must belong to it, and the step's recorded key set
    must still be readable. Anything else refuses the request outright rather
    than deleting on an authority the journal does not give — a key list from
    elsewhere, or one replayed against a later deletion of a namespace
    re-created under the same name.
    """
    if journal.get("journal_id") != request.journal_id:
        raise HTTPException(
            status_code=409,
            detail=f"Namespace {request.namespace!r} is being deleted as "
            f"{journal.get('journal_id')!r}, not {request.journal_id!r}; nothing is deleted.",
        )
    try:
        step = await registry.get_namespace_deletion_step_keys(
            request.namespace, request.step_order
        )
    except Exception as e:
        raise HTTPException(
            status_code=503,
            detail=f"Registry could not confirm step {request.step_order} of the deletion "
            f"of namespace {request.namespace!r}: {e}",
        ) from e
    if step is None:
        raise HTTPException(
            status_code=409,
            detail=f"The deletion journal of namespace {request.namespace!r} has no "
            f"file-storage step {request.step_order}; nothing is deleted.",
        )
    if step.get("journal_id") != request.journal_id:
        raise HTTPException(
            status_code=409,
            detail=f"Step {request.step_order} of namespace {request.namespace!r} belongs "
            f"to deletion {step.get('journal_id')!r}, not to {request.journal_id!r}; "
            "nothing is deleted.",
        )
    if not step.get("keys_available"):
        raise HTTPException(
            status_code=409,
            detail=f"Step {request.step_order} of the deletion of namespace "
            f"{request.namespace!r} no longer has its recorded keys ({step.get('reason')}); "
            "nothing is deleted.",
        )
    return {str(k) for k in (step.get("keys") or [])}


# The deletion-journal states a namespace deletion runs or resumes from.
_DELETION_RUNNING = ("in_progress", "failed", "completed_with_warnings")


@router.post(
    "/storage/delete",
    summary="Delete the stored objects of a namespace being deleted",
    description="""
Remove objects from file storage on behalf of namespace deletion. The
Registry's deletion journal records each file's storage key before any
metadata is removed and sends those keys here, naming the journal and the
step they come from, so the step can be retried even after the files'
records are gone while only that step's own keys are ever removed.

Guards, because this removes bytes outright:
- wip-admins / wip-services only;
- the request names the deletion it comes from (`journal_id`, `step_order`).
  One that names no step is refused with 422, and one naming a journal other
  than the running deletion's, a step that journal does not have, or a step
  whose recorded keys can no longer be read with 409;
- the Registry must hold a deletion journal for the namespace that is
  still running (`in_progress`, `failed` or `completed_with_warnings`, the
  states a deletion resumes from), and the namespace must not be live —
  without such a journal, or for a live namespace, the request is refused
  with 409, and with an unreachable Registry with 503. A namespace that is
  gone, locked, or not visible to this service's key is never by itself a
  reason to delete bytes;
- a key the step did not record is refused per key and left untouched, as is
  a key whose file record belongs to a different namespace.

Deleting an object that does not exist counts as deleted, so a retried
request is safe. Once the guards pass the request answers 200 and reports
per key in `deleted`, `refused` and `failed`: a store that refused a key
reaches `failed`. An object store this service cannot reach stops the
request with 503 and no per-key report.
    """,
    dependencies=[
        Depends(require_groups(PRIVILEGED_GROUPS)),
        Depends(require_file_storage),
    ],
)
async def delete_namespace_storage_objects(request: StorageDeleteRequest) -> dict:
    """Delete stored objects for a namespace that is being deleted."""
    from ..models.file import File as FileModel

    try:
        registry = get_registry_client()
        ns_status = await registry.get_namespace_status(request.namespace)
        journal = await registry.get_namespace_deletion_journal(request.namespace)
    except Exception as e:
        raise HTTPException(
            status_code=503,
            detail=f"Registry could not confirm that namespace {request.namespace!r} "
            f"is being deleted: {e}",
        ) from e
    # Bytes go only on a positive signal: a deletion journal the Registry is
    # still running. The namespace's own status cannot give it — the
    # Registry answers 404 alike for a namespace that is gone and one this
    # service's key holds no grant on, and "locked" (what a platform-admin
    # key sees mid-deletion) does not say which deletion — and a completed
    # journal may belong to an earlier deletion of a namespace since
    # re-created under the same name.
    if journal is None or journal.get("status") not in _DELETION_RUNNING:
        raise HTTPException(
            status_code=409,
            detail=f"No deletion of namespace {request.namespace!r} is in progress; "
            "stored objects are only deleted while one is.",
        )
    if ns_status not in (None, "locked"):
        raise HTTPException(
            status_code=409,
            detail=f"Namespace {request.namespace!r} is {ns_status!r}. Stored objects are "
            "only deleted for a namespace whose deletion is in progress (locked) or done.",
        )

    keys = list(dict.fromkeys(request.storage_keys))
    # The keys are only the deletion's if its journal says so: a list that
    # arrives while some deletion runs under the name is not authority.
    recorded = await _recorded_step_keys(registry, journal, request)

    owners: dict[str, set[str]] = {}
    for file_doc in await FileModel.find({"storage_key": {"$in": keys}}).to_list():
        owners.setdefault(file_doc.storage_key, set()).add(file_doc.namespace)

    storage = get_file_storage_client()
    deleted = 0
    refused: list[dict] = []
    failed: list[dict] = []
    for key in keys:
        if key not in recorded:
            refused.append({
                "storage_key": key,
                "reason": f"not recorded by step {request.step_order} of namespace "
                f"{request.namespace!r}'s deletion journal",
            })
            continue
        foreign = sorted(ns for ns in owners.get(key, set()) if ns != request.namespace)
        if foreign:
            refused.append({"storage_key": key, "owner_namespaces": foreign})
            continue
        try:
            await storage.delete(key)
            deleted += 1
        except FileStorageNotFoundError:
            # Already gone (a retried request, or a store that answers
            # NoSuchKey): the object is not there, which is what was asked.
            deleted += 1
        except FileStorageError as e:
            failed.append({"storage_key": key, "error": str(e)})

    if refused or failed:
        logger.warning(
            "Namespace %r storage cleanup: %d deleted, %d refused, %d failed",
            request.namespace, deleted, len(refused), len(failed),
        )
    else:
        logger.info("Namespace %r storage cleanup: %d deleted", request.namespace, deleted)
    return {
        "namespace": request.namespace,
        "deleted": deleted,
        "refused": refused,
        "failed": failed,
    }


@router.get(
    "/orphans/list",
    response_model=list[FileResponse],
    summary="List orphan files",
    description="""
List files that are not referenced by any active document.

Useful for cleanup operations. By default returns all orphans
(older_than_hours=0); pass older_than_hours=N to exclude recent uploads
and allow time for documents to be created after file upload.
    """,
    dependencies=[Depends(require_file_storage)]
)
async def list_orphan_files(
    older_than_hours: int = Query(0, ge=0, le=720, description="Only return orphans older than N hours (0 = all)"),
    limit: int = Query(100, ge=1, le=1000, description="Maximum number to return"),
    identity: UserIdentity = Depends(require_api_key)
):
    """List orphan files. Admin-only (operational cleanup endpoint)."""
    # CASE-384 — operational/maintenance endpoint that lists files across
    # all namespaces. Restrict to superadmin; non-admin keys cannot
    # enumerate files outside their own scope.
    if not is_superadmin(identity):
        from fastapi import HTTPException
        raise HTTPException(
            status_code=403,
            detail="Orphan listing is an admin-only operation",
        )
    service = get_file_service()
    return await service.find_orphans(older_than_hours=older_than_hours, limit=limit)


@router.get(
    "/by-checksum/{checksum}",
    response_model=list[FileResponse],
    summary="Find files by checksum",
    description="Find files with the same content (duplicate detection).",
    dependencies=[Depends(require_file_storage)]
)
async def find_by_checksum(
    checksum: str,
    identity: UserIdentity = Depends(require_api_key)
):
    """Find files by checksum (within the caller's accessible namespaces)."""
    # Restrict checksum search to the namespaces the caller can read (for
    # an administrator, every namespace but one locked for deletion): a
    # cross-namespace checksum lookup would leak file existence to
    # unauthorised callers.
    accessible = await resolve_accessible_namespaces(identity)
    service = get_file_service()
    return await service.get_by_checksum(checksum, namespaces=accessible)


@router.get(
    "/health/integrity",
    response_model=FileIntegrityResponse,
    summary="Check file integrity",
    description="""
Check file storage integrity.

Detects:
- Orphan files (uploaded but not referenced)
- Missing storage (file record exists but content missing from the object store)
- Broken references (deleted files still referenced by documents)
    """,
    dependencies=[Depends(require_file_storage)]
)
async def check_file_integrity(
    identity: UserIdentity = Depends(require_api_key)
):
    """Check file integrity. Admin-only (system-wide operational check)."""
    # CASE-384 — system-wide integrity check; restrict to superadmin.
    if not is_superadmin(identity):
        from fastapi import HTTPException
        raise HTTPException(
            status_code=403,
            detail="File integrity check is an admin-only operation",
        )
    service = get_file_service()
    return await service.check_integrity()
