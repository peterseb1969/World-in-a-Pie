"""File service for managing file entities and storage operations."""

import hashlib
import logging
import math
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

import httpx
from beanie.odm.enums import SortDirection
from beanie.odm.utils.encoder import Encoder
from pymongo import ReturnDocument

from wip_auth import RegistryUnavailableError
from wip_auth.fastapi_helpers import entity_visible
from wip_auth.resolve import resolve_entity_ids

# Import identity helper from wip-auth
from ..api.auth import get_identity_string
from ..models.api_models import (
    FileDownloadResponse,
    FileIntegrityIssue,
    FileIntegrityResponse,
    FileListResponse,
    FileResponse,
    FileUploadMetadata,
    UpdateFileMetadataRequest,
)
from ..models.file import File, FileMetadata, FileReference, FileStatus
from .errors import dependency_unavailable
from .file_storage_client import (
    FileStorageError,
    FileStorageNotFoundError,
    get_file_storage_client,
    is_file_storage_enabled,
)
from .file_validation import content_type_matches
from .namespace_scope import and_namespace
from .nats_client import EventType, publish_file_event
from .registry_client import (
    RegistryError,
    RegistryUnreachableError,
    _row_failure,
    _status_error,
    get_registry_client,
)

logger = logging.getLogger(__name__)


async def resolve_allowed_templates(
    entries: list[str] | None, namespace: str,
) -> list[str] | None:
    """The canonical template ids a file's ``allowed_templates`` names.

    Each entry may be anything that names a template — its value, ``NS:VALUE``,
    its id or a synonym — and is resolved through the Registry in the file's
    namespace, bypassing the cache (the result is stored). An entry that names
    no template is refused. None or an empty list means no restriction.
    """
    wanted = [e.strip() for e in entries or [] if e and e.strip()]
    if not wanted:
        return None
    ambiguous: dict[str, Any] = {}
    resolved = await resolve_entity_ids(
        wanted, "template", namespace, bypass_cache=True, strict=False, ambiguous=ambiguous,
    )
    await _drop_hidden(resolved)
    missing = [e for e in wanted if e not in resolved]
    if missing:
        raise FileServiceError(
            _unresolved_allowed_templates(missing, ambiguous, namespace),
            "validation_failed", rule="unresolved_template",
        )
    return list(dict.fromkeys(resolved[e] for e in wanted))


async def _drop_hidden(resolved: dict[str, str]) -> None:
    """Drop the entries that resolved to a template hidden from the caller.

    The Registry resolves with the service's access, so a template in a
    namespace the caller may not reference (the inbound gate's rule) would
    resolve and be stored. Dropped, it is refused as one that names nothing,
    and the answer cannot tell the two apart.
    """
    for entry, template_id in list(resolved.items()):
        if not await entity_visible(template_id, "template", bypass_cache=True):
            del resolved[entry]


def _unresolved_allowed_templates(
    missing: list[str], ambiguous: dict[str, Any], namespace: str,
) -> str:
    """Why the list was refused, per entry. An entry naming several templates
    gets the resolver's own refusal, with its candidates: nothing picks one, and
    "name no template" would send the reader to look for a template that is
    there. The rest genuinely resolve to nothing in this namespace — an unknown
    name, or one whose template is no longer active, which the resolver answers
    alike."""
    amb = [e for e in missing if e in ambiguous]
    plain = [e for e in missing if e not in amb]
    parts = [str(ambiguous[e]) for e in amb]
    if plain:
        parts.append(
            f"allowed_templates {plain} name no template in namespace '{namespace}' "
            "(unknown, or a template that is no longer active)"
        )
    return ". ".join(parts)


async def _refuse_unmet_restriction(existing: File, wanted: list[str] | None) -> None:
    """Refuse a re-upload of stored bytes whose requested restriction the
    stored file does not carry.

    Identical bytes are one file per namespace, so an upload that finds them
    stored returns that file instead of writing again. If the caller asked for
    ``allowed_templates`` and the file it gets back is open to more templates
    than that, the restriction it stated did not take effect — and reporting
    the upload as successful would say it did. So the mismatch is refused
    (the safe default: a stated restriction either holds or the write fails).
    ``allowed_templates`` None means the upload did not address the
    restriction, and the file is returned as it stands.
    """
    if wanted is None:
        return
    stored = await stored_allowed_templates(existing) or []
    if set(wanted) == set(stored):
        return
    raise FileServiceError(
        f"These bytes are already stored in namespace '{existing.namespace}' as file "
        f"{existing.file_id}, whose allowed_templates is "
        f"{stored or 'open (no restriction)'}; this upload asked for {wanted}. "
        f"Reference {existing.file_id} as it stands, or upload without "
        "allowed_templates to take it unchanged.",
        "invalid_state", rule="restriction_mismatch",
    )


async def _restriction_refusal(
    file_doc: File, template_id: str | None, check: bool,
) -> str | None:
    """Why this document may not use the file, or None when it may.

    check False skips the comparison entirely: a validation whose subject is
    not a stored template has no canonical id for the file's list to name.
    """
    if not check:
        return None
    allowed = await stored_allowed_templates(file_doc)
    if allowed is None or template_id in allowed:
        return None
    return (
        f"File {file_doc.file_id} may only be used by templates {allowed}; "
        f"this document's template is {template_id}"
    )


async def stored_allowed_templates(file_doc: File) -> list[str] | None:
    """A stored file's ``allowed_templates`` as canonical template ids.

    A row written by a current upload or PATCH holds ids; one stored before
    that, or restored from an older archive, can still hold values. Comparing
    such a row against a document's canonical id by spelling would refuse the
    very template the entry names, so the entries are resolved here as well —
    through the Registry, in the file's namespace — and the repaired list is
    written back, conditional on the list it replaces. The startup conversion
    is a single background task; this is what makes a row that missed it
    enforce what it means the first time it is used.

    An entry that resolves to nothing keeps its spelling: it then matches no
    template, so the file stays restricted instead of opening up. A Registry
    that cannot answer is an outage, never an answer about the file.
    """
    entries = file_doc.allowed_templates
    wanted = [e.strip() for e in entries or [] if e and e.strip()]
    if not wanted:
        return None
    ids = await _allowed_template_ids(file_doc, wanted, bypass_cache=False)
    if ids != entries:
        # The list is about to be persisted, and a write never takes its ids
        # from the cache: a stale entry would pin a dead id into the row. A
        # row that already holds ids matches its cached answer and skips this.
        ids = await _allowed_template_ids(file_doc, wanted, bypass_cache=True)
    if ids != entries:
        await File.find(
            {"file_id": file_doc.file_id, "allowed_templates": entries}
        ).set({"allowed_templates": ids})
        file_doc.allowed_templates = ids
    return ids


async def _allowed_template_ids(
    file_doc: File, wanted: list[str], *, bypass_cache: bool,
) -> list[str]:
    """``wanted`` as canonical template ids in the file's namespace; an entry
    that resolves to nothing keeps its spelling."""
    try:
        resolved = await resolve_entity_ids(
            wanted, "template", file_doc.namespace,
            bypass_cache=bypass_cache, strict=False,
        )
    except RegistryUnavailableError as e:
        raise dependency_unavailable(
            "registry", f"allowed_templates of file {file_doc.file_id}", e,
        ) from e
    return list(dict.fromkeys(resolved.get(e, e) for e in wanted))


class FileServiceError(Exception):
    """Error in file service operations.

    Carries the ``error_code`` a bulk result reports for it (and, where one
    code covers several rules, the rule that failed, as ``details.rule``).
    Untyped raises are server-side failures: ``internal_error``.
    """

    def __init__(self, message: str, code: str = "internal_error", rule: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details: dict[str, Any] | None = {"rule": rule} if rule else None


def _content_type_filter(content_type: str | None) -> Any:
    """The ``content_type`` condition of a file listing, or None for none.

    "*/*" (the platform's any-type spelling) and "*" filter nothing. Otherwise
    a stored type matches by the allowlist's rule (content_type_matches): a
    value ending in "*" is a prefix ("image/*" lists image/png), any other is
    the type exactly, case ignored and parameters ("; charset=utf-8") not part
    of it on either side — an upload stores the type as sent. The value is
    caller text landing in a pattern, escaped so a stray metacharacter can
    neither 500 the query nor widen the match (same literal-text rule as term
    search).
    """
    wanted = (content_type or "").split(";")[0].strip()
    if not wanted or wanted in ("*", "*/*"):
        return None
    if wanted.endswith("*"):
        return {"$regex": f"^\\s*{re.escape(wanted[:-1])}", "$options": "i"}
    return {"$regex": f"^\\s*{re.escape(wanted)}\\s*(;|$)", "$options": "i"}


def _integrity_status(issues: list, summary: dict[str, int]) -> str:
    """error / warning by the worst issue; incomplete when some objects went
    unchecked and nothing was found; healthy only when everything was checked."""
    if any(i.severity == "error" for i in issues):
        return "error"
    if issues:
        return "warning"
    if summary["storage_check_failed"] or summary["storage_not_checked"]:
        return "incomplete"
    return "healthy"


class FileService:
    """
    Service for file entity management.

    Handles:
    - File upload (Registry ID generation + object storage + MongoDB metadata)
    - File retrieval and pre-signed download URLs
    - File deletion (soft-delete)
    - Reference count tracking
    - Orphan detection
    - Validation against field constraints
    """

    async def upload_file(
        self,
        content: bytes,
        filename: str,
        content_type: str,
        namespace: str,
        metadata: FileUploadMetadata | None = None,
        file_id: str | None = None,
    ) -> FileResponse:
        """
        Upload a file to storage.

        1. Generate file ID from Registry
        2. Compute checksum
        3. Upload to the object store
        4. Create File document in MongoDB

        Args:
            content: File content as bytes
            filename: Original filename
            content_type: MIME type
            metadata: Optional metadata (description, tags, category, etc.)
            namespace: Namespace for the file (required — no default)

        Returns:
            FileResponse with file details

        Raises:
            FileServiceError: If upload fails
        """
        if not is_file_storage_enabled():
            raise FileServiceError("File storage is not enabled", "invalid_state", rule="storage_disabled")

        # Sanitise filename (L2 — prevent header injection, path traversal)
        from .file_validation import blocked_extension, sanitize_filename
        filename = sanitize_filename(filename)
        # The route refuses this with a 415 already; this keeps the check for
        # every caller of upload_file. A restore or merge copies File records
        # as archived and does not judge their names again, so a file stored
        # before the blocklist applied can still carry a blocked extension.
        ext = blocked_extension(filename)
        if ext:
            raise FileServiceError(
                f"File extension '{ext}' is not allowed for security reasons",
                "validation_failed", rule="blocked_extension",
            )

        # Get authenticated identity
        actor = get_identity_string()

        # Resolve the template restriction before anything is minted or stored.
        allowed_templates = await resolve_allowed_templates(
            metadata.allowed_templates if metadata else None, namespace,
        )

        # Compute checksum
        checksum = hashlib.sha256(content).hexdigest()

        # Generate file ID from Registry (or use pre-assigned ID for restore/migration).
        # Identity is content-addressed: same checksum in same namespace reuses the
        # existing file_id (CASE-32).
        try:
            registry = get_registry_client()
            file_id, already_exists = await self._generate_file_id(
                registry, checksum, actor, namespace=namespace, entry_id=file_id,
            )
        except RegistryUnreachableError as e:
            raise FileServiceError(
                f"Registry did not answer while generating the file ID — retry shortly ({e})",
                "registry_error",
                rule="registry_unavailable",
            ) from e
        except RegistryError as e:
            raise FileServiceError(f"Failed to generate file ID: {e}", "registry_error") from e
        except httpx.TransportError as e:
            raise FileServiceError(
                f"Registry unreachable while generating the file ID — retry shortly ({e})",
                "registry_error",
                rule="registry_unavailable",
            ) from e

        # If Registry already had this checksum in this namespace, the File
        # document should already exist — return it without re-uploading or
        # re-inserting. This makes upload_file idempotent for identical bytes.
        # A soft-deleted file is the exception: re-uploading its bytes brings
        # it back under the same file_id, as re-posting a deleted document's
        # identity does. Inactive means retired, not gone.
        if already_exists:
            existing = await File.find_one({"file_id": file_id})
            if existing is not None:
                if existing.status == FileStatus.INACTIVE:
                    return await self._revive_from_upload(
                        existing, content, metadata, allowed_templates, actor,
                    )
                await _refuse_unmet_restriction(existing, allowed_templates)
                return self._to_response(existing)
            # Fallback: Registry has the entry but Mongo does not (e.g. after
            # a partial failure or data loss). Fall through and re-create the
            # File doc + storage object with the existing file_id.

        # Upload to the object store (storage_key = file_id)
        try:
            storage = get_file_storage_client()
            await storage.upload(
                storage_key=file_id,
                content=content,
                content_type=content_type,
                metadata={
                    "filename": filename,
                    "checksum": checksum,
                    "uploaded_by": actor or "unknown",
                }
            )
        except FileStorageError as e:
            raise FileServiceError(f"Failed to upload file to storage: {e}") from e

        # Create File document in MongoDB
        now = datetime.now(UTC)
        file_metadata = FileMetadata(
            description=metadata.description if metadata else None,
            tags=metadata.tags if metadata else [],
            category=metadata.category if metadata else None,
            custom=metadata.custom if metadata else {},
        )

        file_doc = File(
            namespace=namespace,
            file_id=file_id,
            filename=filename,
            content_type=content_type,
            size_bytes=len(content),
            checksum=checksum,
            storage_key=file_id,
            metadata=file_metadata,
            status=FileStatus.ORPHAN,  # Orphan until referenced
            reference_count=0,
            allowed_templates=allowed_templates,
            uploaded_at=now,
            uploaded_by=actor,
        )

        await file_doc.insert()

        # Publish NATS event
        await publish_file_event(
            EventType.FILE_UPLOADED,
            self._file_to_event_payload(file_doc),
            changed_by=actor,
        )

        return self._to_response(file_doc)

    async def _generate_file_id(
        self,
        registry,
        checksum: str,
        created_by: str | None,
        namespace: str,
        entry_id: str | None = None,
    ) -> tuple[str, bool]:
        """Generate a file ID from the Registry using the SHA-256 checksum as
        the composite key (content-addressed identity, CASE-32).

        Returns (file_id, already_exists). If already_exists is True, the
        Registry already had an entry for these bytes in this namespace and
        the caller should reuse the existing File document instead of
        inserting a new one.
        """
        item = {
            "namespace": namespace,
            "entity_type": "files",
            "composite_key": {"checksum": checksum},
            "created_by": created_by,
            "metadata": {"type": "file"},
        }
        if entry_id:
            item["entry_id"] = entry_id

        async with httpx.AsyncClient(timeout=registry.timeout) as client:
            response = await client.post(
                f"{registry.base_url}/api/registry/entries/register",
                headers=registry._get_headers(),
                json=[item]
            )

            if response.status_code != 200:
                # A 5xx is the Registry not answering, a 4xx a refusal.
                raise _status_error("Failed to generate file ID", response)

            data = response.json()
            result = data["results"][0]

            if result["status"] == "error":
                # Read the row by what it codes: the Registry's own failed
                # write is an outage, a row that settled this key a refusal.
                raise _row_failure("Registration error", result)

            return result["registry_id"], result["status"] == "already_exists"

    async def get_file(self, file_id: str) -> FileResponse | None:
        """
        Get file metadata by ID.

        Args:
            file_id: File ID (FILE-XXXXXX)

        Returns:
            FileResponse or None if not found
        """
        file_doc = await File.find_one({"file_id": file_id})
        if not file_doc:
            return None
        return self._to_response(file_doc)

    async def get_download_url(
        self,
        file_id: str,
        expires_in: int = 3600
    ) -> FileDownloadResponse | None:
        """
        Generate a pre-signed download URL for a file.

        Args:
            file_id: File ID (FILE-XXXXXX)
            expires_in: URL expiration time in seconds (default: 1 hour)

        Returns:
            FileDownloadResponse with pre-signed URL, or None if not found

        Raises:
            FileServiceError: invalid_state — rule storage_disabled (storage
                off) or file_deleted (the file is inactive).
            FileStorageUnavailableError: the object store is unreachable.
        """
        if not is_file_storage_enabled():
            raise FileServiceError("File storage is not enabled", "invalid_state", rule="storage_disabled")

        file_doc = await File.find_one({"file_id": file_id})
        if not file_doc:
            return None

        if file_doc.status == FileStatus.INACTIVE:
            raise FileServiceError("File has been deleted", "invalid_state", rule="file_deleted")

        try:
            storage = get_file_storage_client()
            url = await storage.generate_download_url(
                storage_key=file_doc.storage_key,
                expires_in=expires_in,
                filename=file_doc.filename,
            )
        except FileStorageError as e:
            raise FileServiceError(f"Failed to generate download URL: {e}") from e

        return FileDownloadResponse(
            file_id=file_doc.file_id,
            filename=file_doc.filename,
            content_type=file_doc.content_type,
            size_bytes=file_doc.size_bytes,
            download_url=url,
            expires_in=expires_in,
        )

    async def download_file(self, file_id: str) -> tuple[bytes, File] | None:
        """
        Download file content.

        Args:
            file_id: File ID (FILE-XXXXXX)

        Returns:
            Tuple of (content bytes, File document), or None if not found

        Raises:
            FileServiceError: invalid_state — rule storage_disabled or
                file_deleted; internal_error when the store fails the read.
            FileStorageUnavailableError: the object store is unreachable.
        """
        if not is_file_storage_enabled():
            raise FileServiceError("File storage is not enabled", "invalid_state", rule="storage_disabled")

        file_doc = await File.find_one({"file_id": file_id})
        if not file_doc:
            return None

        if file_doc.status == FileStatus.INACTIVE:
            raise FileServiceError("File has been deleted", "invalid_state", rule="file_deleted")

        try:
            storage = get_file_storage_client()
            content = await storage.download(file_doc.storage_key)
            return content, file_doc
        except FileStorageError as e:
            raise FileServiceError(f"Failed to download file: {e}") from e

    async def delete_file(
        self,
        file_id: str,
        force: bool = False
    ) -> bool:
        """
        Soft-delete a file.

        Args:
            file_id: File ID (FILE-XXXXXX)
            force: If True, delete even if file is referenced by documents

        Returns:
            True if deleted, False if not found

        Raises:
            FileServiceError: If file is referenced and force=False
        """
        file_doc = await File.find_one({"file_id": file_id})
        if not file_doc:
            return False

        if file_doc.status == FileStatus.INACTIVE:
            return True  # Already deleted

        if file_doc.reference_count > 0 and not force:
            raise FileServiceError(
                f"File is referenced by {file_doc.reference_count} document(s). "
                "Use force=true to delete anyway.",
                "invalid_state", rule="referenced"
            )

        actor = get_identity_string()

        file_doc.status = FileStatus.INACTIVE
        file_doc.updated_at = datetime.now(UTC)
        file_doc.updated_by = actor
        await self._set_fields(file_doc, ("status", "updated_at", "updated_by"))

        # Publish NATS event
        await publish_file_event(
            EventType.FILE_DELETED,
            self._file_to_event_payload(file_doc),
            changed_by=actor,
        )

        return True

    async def _revive_from_upload(
        self,
        file_doc: File,
        content: bytes,
        metadata: FileUploadMetadata | None,
        allowed_templates: list[str] | None,
        actor: str | None,
    ) -> FileResponse:
        """Bring a soft-deleted file back from a re-upload of its bytes.

        The bytes are written again: a soft-deleted file's object is not
        watched by the integrity scan, so it may be gone, and the caller has
        handed us exactly the bytes the file is. Metadata fields the upload
        sends with a value replace the stored ones; fields it omits keep
        their values, and so do fields it sends empty: a form field sent
        empty reads as not sent, so an upload cannot clear a field. PATCH
        /files clears one.
        """
        try:
            storage = get_file_storage_client()
            await storage.upload(
                storage_key=file_doc.storage_key,
                content=content,
                content_type=file_doc.content_type,
                metadata={
                    "filename": file_doc.filename,
                    "checksum": file_doc.checksum,
                    "uploaded_by": file_doc.uploaded_by or "unknown",
                },
            )
        except FileStorageError as e:
            raise FileServiceError(f"Failed to upload file to storage: {e}") from e

        if metadata is not None:
            if metadata.description is not None:
                file_doc.metadata.description = metadata.description
            if metadata.tags:
                file_doc.metadata.tags = metadata.tags
            if metadata.category is not None:
                file_doc.metadata.category = metadata.category
            if metadata.custom:
                file_doc.metadata.custom.update(metadata.custom)
            if metadata.allowed_templates is not None:
                file_doc.allowed_templates = allowed_templates

        await self._mark_live(file_doc, actor)
        return self._to_response(file_doc)

    async def _mark_live(self, file_doc: File, actor: str | None) -> None:
        """Write a revival: the metadata as changed, and the status derived
        from the reference count as stored when the write lands (a reference
        added meanwhile makes it active), in one atomic write."""
        file_doc.updated_at = datetime.now(UTC)
        file_doc.updated_by = actor
        encoded = Encoder().encode(file_doc)
        stored = await File.get_motor_collection().find_one_and_update(
            {"file_id": file_doc.file_id},
            [{"$set": {
                **{f: {"$literal": encoded[f]}
                   for f in ("metadata", "allowed_templates", "updated_at", "updated_by")},
                "status": {"$cond": [{"$gt": ["$reference_count", 0]},
                                     FileStatus.ACTIVE.value, FileStatus.ORPHAN.value]},
                "reclaim_failed": None,
            }}],
            return_document=ReturnDocument.AFTER,
        )
        if stored:
            file_doc.status = FileStatus(stored["status"])
            file_doc.reference_count = stored.get("reference_count", 0)
        await publish_file_event(
            EventType.FILE_UPDATED,
            self._file_to_event_payload(file_doc),
            changed_by=actor,
        )

    async def reactivate_file(self, file_id: str) -> tuple[File, bool] | None:
        """Bring a soft-deleted file back without its bytes.

        Returns (file, reactivated) — reactivated is False for a file that was
        not inactive — or None when there is no such file. Refuses
        (invalid_state, rule storage_missing) when the object store no longer
        holds the file's bytes: a live record whose download fails would be
        worse than the inactive one. Re-uploading the bytes revives it then.
        """
        file_doc = await File.find_one({"file_id": file_id})
        if not file_doc:
            return None
        if file_doc.status != FileStatus.INACTIVE:
            return file_doc, False

        if not is_file_storage_enabled():
            raise FileServiceError("File storage is not enabled", "invalid_state", rule="storage_disabled")
        try:
            present = await get_file_storage_client().exists(file_doc.storage_key)
        except FileStorageError as e:
            raise FileServiceError(f"Could not check the file's bytes in storage: {e}") from e
        if not present:
            raise FileServiceError(
                "The file's bytes are no longer in storage — upload the same bytes "
                "again to bring the file back",
                "invalid_state", rule="storage_missing",
            )

        await self._mark_live(file_doc, get_identity_string())
        return file_doc, True

    async def hard_delete_file(
        self,
        file_id: str,
        *,
        except_document: str | None = None,
        except_version: int | None = None,
    ) -> bool:
        """
        Permanently delete a file from storage and database.

        Requires the file to be inactive and referenced by nothing: refused
        (invalid_state, rule ``referenced``, naming the documents) while its
        count is above 0 or any active document references it — a
        force-soft-deleted file keeps both. ``except_document`` (and
        ``except_version``) leave out a document whose own hard delete is
        releasing the file. The bytes go before the record; when the object
        store refuses (access denied, object lock) the record is kept, so the
        file stays findable, and the refusal is raised (rule
        ``storage_refused``) — never reported as deleted.

        Returns True if deleted, False if not found.
        """
        file_doc = await File.find_one({"file_id": file_id})
        if not file_doc:
            return False

        if file_doc.status != FileStatus.INACTIVE:
            raise FileServiceError("Only inactive files can be hard-deleted", "invalid_state", rule="not_inactive")

        holders = await self.live_referrers(
            file_id, except_document=except_document, except_version=except_version,
        )
        if holders or (except_document is None and file_doc.reference_count > 0):
            named = f": {', '.join(holders)}" if holders else ""
            raise FileServiceError(
                f"File {file_id} is still referenced by documents{named} — "
                "remove those references before hard-deleting it",
                "invalid_state", rule="referenced",
            )

        if is_file_storage_enabled():
            try:
                await get_file_storage_client().delete(file_doc.storage_key)
            except FileStorageNotFoundError:
                pass  # already gone: nothing left to reclaim
            except FileStorageError as e:
                raise FileServiceError(
                    f"The object store refused to delete the bytes of file {file_id}; "
                    f"the file record is kept ({e})",
                    rule="storage_refused",
                ) from e

        await file_doc.delete()
        return True

    async def update_metadata(
        self,
        file_id: str,
        request: UpdateFileMetadataRequest
    ) -> FileResponse | None:
        """
        Update file metadata.

        Args:
            file_id: File ID (FILE-XXXXXX)
            request: Metadata updates

        Returns:
            Updated FileResponse, or None if not found

        Raises:
            FileServiceError: invalid_state, rule file_deleted (the file is
                inactive); validation_failed, rule unresolved_template (an
                allowed_templates entry names no template).
        """
        file_doc = await File.find_one({"file_id": file_id})
        if not file_doc:
            return None

        if file_doc.status == FileStatus.INACTIVE:
            raise FileServiceError("Cannot update deleted file", "invalid_state", rule="file_deleted")

        actor = get_identity_string()

        # Update metadata fields if provided
        if request.description is not None:
            file_doc.metadata.description = request.description
        if request.tags is not None:
            file_doc.metadata.tags = request.tags
        if request.category is not None:
            file_doc.metadata.category = request.category
        if request.custom is not None:
            file_doc.metadata.custom.update(request.custom)
        if request.allowed_templates is not None:
            # An empty list clears the restriction, as an omitted upload field does.
            file_doc.allowed_templates = await resolve_allowed_templates(
                request.allowed_templates, file_doc.namespace,
            )

        file_doc.updated_at = datetime.now(UTC)
        file_doc.updated_by = actor
        await self._set_fields(file_doc, ("metadata", "allowed_templates", "updated_at", "updated_by"))

        # Publish NATS event
        await publish_file_event(
            EventType.FILE_UPDATED,
            self._file_to_event_payload(file_doc),
            changed_by=actor,
        )

        return self._to_response(file_doc)

    # Public sort names whose stored field is named differently ("size" was
    # published before the field was called size_bytes; sorting on "size"
    # sorted on nothing).
    _FILE_SORT_STORAGE: ClassVar[dict[str, str]] = {"size": "size_bytes"}
    _FILE_SORT_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"uploaded_at", "filename", "content_type", "size"}
    )

    async def list_files(
        self,
        status: FileStatus | None = None,
        content_type: str | None = None,
        category: str | None = None,
        tags: list[str] | None = None,
        uploaded_by: str | None = None,
        page: int = 1,
        page_size: int = 20,
        ns_filter: dict | None = None,
        sort_by: str | None = None,
        sort_order: str | None = None,
    ) -> FileListResponse:
        """
        List files with pagination and filters.

        Args:
            status: Filter by status
            content_type: Filter by MIME type: exact, or a prefix ending in "*"
                (e.g. "image/*", "application/vnd.openxmlformats-officedocument.*");
                "*/*" or "*" filters nothing
            category: Filter by category
            tags: Filter by tags (all must match)
            uploaded_by: Filter by uploader
            page: Page number (1-indexed)
            page_size: Items per page
            ns_filter: Namespace filter dict from resolve_namespace_filter()
            sort_by: uploaded_at (default), filename, content_type or size
            sort_order: asc or desc (default); ties break on file_id

        Returns:
            FileListResponse with paginated results

        Raises:
            ValueError: an unknown sort field or order.
        """
        query: dict = and_namespace({}, ns_filter)

        if status:
            query["status"] = status.value
        type_filter = _content_type_filter(content_type)
        if type_filter is not None:
            query["content_type"] = type_filter
        if category:
            query["metadata.category"] = category
        if tags:
            query["metadata.tags"] = {"$all": tags}
        if uploaded_by:
            query["uploaded_by"] = uploaded_by

        # Count total
        total = await File.find(query).count()

        # Fetch page
        skip = (page - 1) * page_size
        field = (sort_by or "uploaded_at").strip() or "uploaded_at"
        order = (sort_order or "desc").strip().lower() or "desc"
        if order not in ("asc", "desc"):
            raise ValueError(f"Invalid sort_order '{sort_order}'. Must be 'asc' or 'desc'.")
        if field not in self._FILE_SORT_FIELDS:
            raise ValueError(
                f"Unknown sort field '{field}'. Supported: {', '.join(sorted(self._FILE_SORT_FIELDS))}."
            )
        direction = SortDirection.ASCENDING if order == "asc" else SortDirection.DESCENDING
        files = await File.find(query).skip(skip).limit(page_size).sort(
            [(self._FILE_SORT_STORAGE.get(field, field), direction), ("file_id", SortDirection.ASCENDING)]
        ).to_list()

        return FileListResponse(
            items=[self._to_response(f) for f in files],
            total=total,
            page=page,
            page_size=page_size,
            pages=math.ceil(total / page_size) if total > 0 else 0,
        )

    async def update_reference_count(
        self,
        file_id: str,
        delta: int
    ) -> File | None:
        """Change a file's reference count by ``delta``, in one atomic write.

        Called when documents add/remove file references. Two writers that
        attach the same file at once both count: the count is computed by the
        database from the stored value, never written back from a copy read
        earlier, and it never goes below 0. The status follows the new count
        (active above 0, orphan at 0) unless the file is inactive, which a
        reference never undoes.

        Returns the updated File document, or None if not found.
        """
        new_count = {"$max": [0, {"$add": [{"$ifNull": ["$reference_count", 0]}, delta]}]}
        new_status = {"$cond": [
            {"$eq": ["$status", FileStatus.INACTIVE.value]},
            "$status",
            {"$cond": [{"$gt": ["$reference_count", 0]},
                       FileStatus.ACTIVE.value, FileStatus.ORPHAN.value]},
        ]}
        stored = await File.get_motor_collection().find_one_and_update(
            {"file_id": file_id},
            [
                {"$set": {"reference_count": new_count, "updated_at": datetime.now(UTC)}},
                {"$set": {"status": new_status}},
            ],
            return_document=ReturnDocument.AFTER,
        )
        return File.model_validate(stored) if stored else None

    async def live_referrers(
        self,
        file_id: str,
        *,
        except_document: str | None = None,
        except_version: int | None = None,
        limit: int = 10,
    ) -> list[str]:
        """Active documents that reference the file, by document_id — the
        ground truth the reference count only approximates.

        ``except_document`` leaves out the document being deleted (every
        version, or only ``except_version``), whose rows still exist while
        its files are released. Not namespace-scoped: a document in another
        namespace may hold the file too.
        """
        from ..models.document import Document, DocumentStatus

        query: dict[str, Any] = {
            "file_references.file_id": file_id, "status": DocumentStatus.ACTIVE.value,
        }
        if except_document is not None:
            excluded: dict[str, Any] = {"document_id": except_document}
            if except_version is not None:
                excluded["version"] = except_version
            query["$nor"] = [excluded]
        ids = await Document.get_motor_collection().distinct("document_id", query)
        return sorted(ids)[:limit]

    async def live_reference_count(
        self,
        file_id: str,
        *,
        except_document: str | None = None,
        except_version: int | None = None,
    ) -> int:
        """How many references active documents hold to the file — the value
        its reference count should have: a document counts once per field
        that references the file, as its writes count it. Leaves out the
        document being deleted as ``live_referrers`` does."""
        from ..models.document import Document, DocumentStatus

        match: dict[str, Any] = {
            "file_references.file_id": file_id, "status": DocumentStatus.ACTIVE.value,
        }
        if except_document is not None:
            excluded: dict[str, Any] = {"document_id": except_document}
            if except_version is not None:
                excluded["version"] = except_version
            match["$nor"] = [excluded]
        rows = await Document.get_motor_collection().aggregate([
            {"$match": match},
            {"$unwind": "$file_references"},
            {"$match": {"file_references.file_id": file_id}},
            {"$count": "n"},
        ]).to_list(1)
        return rows[0]["n"] if rows else 0

    async def _set_fields(self, file_doc: File, fields: tuple[str, ...]) -> None:
        """Write only ``fields`` of ``file_doc``: a whole-record save would
        write back the reference count it read and undo a concurrent change."""
        encoded = Encoder().encode(file_doc)
        await File.get_motor_collection().update_one(
            {"file_id": file_doc.file_id}, {"$set": {f: encoded[f] for f in fields}},
        )

    async def find_orphans(
        self,
        older_than_hours: int = 0,
        limit: int = 100
    ) -> list[FileResponse]:
        """
        Find orphan files (uploaded but not referenced).

        Args:
            older_than_hours: Only return orphans older than this (0 = all orphans)
            limit: Maximum number to return

        Returns:
            List of orphan FileResponses
        """
        query = {
            "status": FileStatus.ORPHAN.value,
            "reference_count": 0,
        }

        # Only add time filter if older_than_hours > 0
        if older_than_hours > 0:
            cutoff = datetime.now(UTC) - timedelta(hours=older_than_hours)
            query["uploaded_at"] = {"$lt": cutoff}

        orphans = await File.find(query).limit(limit).to_list()

        return [self._to_response(f) for f in orphans]

    async def validate_file_for_field(
        self,
        file_id: str,
        allowed_types: list[str],
        max_size_mb: float,
        *,
        template_id: str | None,
        is_refused: Callable[[str | None, str | None], Awaitable[bool]] | None = None,
        check_template_restriction: bool = True,
    ) -> tuple[bool, str | None, FileReference | None]:
        """
        Validate that a file meets field constraints.

        Args:
            file_id: File ID to validate
            allowed_types: Allowed MIME type patterns (e.g., ["image/*", "application/pdf"])
            max_size_mb: Maximum file size in MB
            template_id: Canonical id of the template of the document that uses
                the file. Required, so no caller can skip the file's template
                restriction by leaving it out; a restricted file is refused when
                it is None.
            check_template_restriction: False skips the file's own
                `allowed_templates` comparison - for a validation whose subject
                is not a stored template (the inline-candidate dry run), where no
                canonical id exists to compare against. The file's existence,
                status, size and type are still checked.

        Returns:
            Tuple of (is_valid, error_message, file_reference)
        """
        file_doc = await File.find_one({"file_id": file_id})
        # A file in a closed namespace the writer cannot read is reported as
        # missing, before anything that would describe it (deleted, size,
        # type): see inbound_gate.
        if file_doc and is_refused is not None and await is_refused(file_doc.namespace, file_id):
            file_doc = None
        if not file_doc:
            return False, f"File not found: {file_id}", None

        if file_doc.status == FileStatus.INACTIVE:
            return False, f"File has been deleted: {file_id}", None

        # Check size
        max_size_bytes = int(max_size_mb * 1024 * 1024)
        if file_doc.size_bytes > max_size_bytes:
            return False, f"File size ({file_doc.size_bytes} bytes) exceeds maximum ({max_size_bytes} bytes)", None

        # Check content type
        if not content_type_matches(file_doc.content_type, allowed_types):
            return False, f"File type '{file_doc.content_type}' not allowed. Allowed: {allowed_types}", None

        # The file's own restriction: the canonical ids of the templates whose
        # documents may use it (None = any). The stored entries are read as ids
        # even on a row that still holds values, so the restriction means the
        # same whatever the row's spelling (stored_allowed_templates).
        refused = await _restriction_refusal(file_doc, template_id, check_template_restriction)
        if refused is not None:
            return False, refused, None

        # Create file reference
        file_ref = FileReference(
            field_path="",  # Will be set by caller
            file_id=file_doc.file_id,
            filename=file_doc.filename,
            content_type=file_doc.content_type,
            size_bytes=file_doc.size_bytes,
            description=file_doc.metadata.description,
        )

        return True, None, file_ref

    #: Live files whose stored object one integrity run checks.
    STORAGE_SWEEP_LIMIT = 1000

    async def _sweep_storage(self, summary: dict[str, int], issues: list) -> None:
        """Check that each live file's object is in the store, counting what
        was checked, what the store refused to answer for, and what lay
        beyond the sweep's limit."""
        storage = get_file_storage_client()
        live = {"status": {"$ne": FileStatus.INACTIVE.value}}
        active_files = await File.find(live).limit(self.STORAGE_SWEEP_LIMIT).to_list()
        summary["storage_not_checked"] = max(0, await File.find(live).count() - len(active_files))
        for file_doc in active_files:
            try:
                exists = await storage.exists(file_doc.storage_key)
            except FileStorageError as e:
                # The store answered and refused: this object is unchecked.
                # (An outage raises FileStorageUnavailableError: a 503.)
                summary["storage_check_failed"] += 1
                if summary["storage_check_failed"] == 1:
                    logger.warning("File integrity: the store refused an object check: %s", e)
                continue
            summary["storage_checked"] += 1
            if not exists:
                summary["missing_storage"] += 1
                issues.append(FileIntegrityIssue(
                    type="missing_storage",
                    severity="error",
                    file_id=file_doc.file_id,
                    message=f"File missing from storage: {file_doc.filename}",
                ))

    async def check_integrity(self) -> FileIntegrityResponse:
        """
        Check file integrity (orphans, missing storage, broken references,
        files a document hard delete could not reclaim).

        The storage sweep says how much it checked: ``storage_checked``
        objects answered, ``storage_check_failed`` the store refused to answer
        for (access denied, a policy), and ``storage_not_checked`` live files
        beyond the sweep's limit. A check that could not be made is not a
        clean result: with any of those and no worse finding the status is
        ``incomplete``, never ``healthy``.

        Returns:
            FileIntegrityResponse with issues found
        """
        issues = []
        summary = {
            "orphan_file": 0,
            "missing_storage": 0,
            "inactive_referenced": 0,
            "unreclaimed_file": 0,
            "storage_checked": 0,
            "storage_check_failed": 0,
            "storage_not_checked": 0,
        }

        # Check for orphan files (status=orphan, older than 24 hours)
        orphans = await self.find_orphans(older_than_hours=24, limit=100)
        for orphan in orphans:
            summary["orphan_file"] += 1
            issues.append(FileIntegrityIssue(
                type="orphan_file",
                severity="warning",
                file_id=orphan.file_id,
                message=f"Orphan file not referenced by any document: {orphan.filename}",
            ))

        # Check for files with storage issues (if storage is enabled)
        if is_file_storage_enabled():
            await self._sweep_storage(summary, issues)

        # Files a document hard delete released but whose bytes the store
        # refused to delete: inactive, recorded, and retried by nothing.
        unreclaimed = await File.find({
            "status": FileStatus.INACTIVE.value,
            "reclaim_failed": {"$ne": None},
        }).limit(100).to_list()
        for file_doc in unreclaimed:
            summary["unreclaimed_file"] += 1
            issues.append(FileIntegrityIssue(
                type="unreclaimed_file",
                severity="warning",
                file_id=file_doc.file_id,
                message=(
                    f"File {file_doc.filename} was left inactive when its bytes could not be "
                    f"deleted ({file_doc.reclaim_failed}); hard-delete it again to reclaim them"
                ),
            ))

        # Check for inactive files still being referenced
        inactive_referenced = await File.find({
            "status": FileStatus.INACTIVE.value,
            "reference_count": {"$gt": 0},
        }).limit(100).to_list()

        for file_doc in inactive_referenced:
            summary["inactive_referenced"] += 1
            issues.append(FileIntegrityIssue(
                type="broken_reference",
                severity="error",
                file_id=file_doc.file_id,
                message=f"Deleted file still referenced by {file_doc.reference_count} document(s)",
            ))

        return FileIntegrityResponse(
            status=_integrity_status(issues, summary),
            checked_at=datetime.now(UTC),
            summary=summary,
            issues=issues,
        )

    async def get_by_checksum(
        self,
        checksum: str,
        namespaces: list[str] | None = None,
    ) -> list[FileResponse]:
        """
        Find files by checksum (for duplicate detection).

        Args:
            checksum: SHA-256 checksum
            namespaces: Restrict the search to files in these namespaces
                (the API passes the caller's readable list, an
                administrator's included). None, from an internal caller
                only, means no filter. It keeps one namespace's checksums
                from leaking into another's duplicate check.

        Returns:
            List of files with matching checksum
        """
        query: dict = {"checksum": checksum}
        if namespaces is not None:
            query["namespace"] = {"$in": namespaces}
        files = await File.find(query).to_list()
        return [self._to_response(f) for f in files]

    @staticmethod
    def _file_to_event_payload(file_doc: File) -> dict:
        """Convert File document to event payload."""
        return {
            "file_id": file_doc.file_id,
            "filename": file_doc.filename,
            "content_type": file_doc.content_type,
            "size_bytes": file_doc.size_bytes,
            "checksum": file_doc.checksum,
            "status": file_doc.status.value if hasattr(file_doc.status, 'value') else file_doc.status,
            "reference_count": file_doc.reference_count,
            "metadata": {
                "description": file_doc.metadata.description,
                "tags": file_doc.metadata.tags,
                "category": file_doc.metadata.category,
            },
            "uploaded_at": file_doc.uploaded_at.isoformat() if file_doc.uploaded_at else None,
            "uploaded_by": file_doc.uploaded_by,
            "updated_at": file_doc.updated_at.isoformat() if file_doc.updated_at else None,
            "updated_by": file_doc.updated_by,
        }

    def _to_response(self, file_doc: File) -> FileResponse:
        """Convert File document to FileResponse."""
        return FileResponse(
            file_id=file_doc.file_id,
            namespace=file_doc.namespace,
            filename=file_doc.filename,
            content_type=file_doc.content_type,
            size_bytes=file_doc.size_bytes,
            checksum=file_doc.checksum,
            storage_key=file_doc.storage_key,
            metadata=file_doc.metadata,
            status=file_doc.status,
            reference_count=file_doc.reference_count,
            allowed_templates=file_doc.allowed_templates,
            uploaded_at=file_doc.uploaded_at,
            uploaded_by=file_doc.uploaded_by,
            updated_at=file_doc.updated_at,
            updated_by=file_doc.updated_by,
        )


# Singleton instance
_service: FileService | None = None


def get_file_service() -> FileService:
    """Get the singleton file service instance."""
    global _service
    if _service is None:
        _service = FileService()
    return _service
