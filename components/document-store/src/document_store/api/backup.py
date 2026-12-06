"""REST endpoints for backup/restore (CASE-23 Phase 3 STEP 5).

This module is the public HTTP surface for the backup/restore subsystem. It
intentionally does **not** import ``wip_archive`` (the archive-format /
remap library) — that is Guardrail 1. All archive interaction goes through
the factory functions in :mod:`document_store.services.backup_service`.

Endpoints
---------

* ``POST /backup/namespaces/{namespace}/backup``
    Create a backup job and start the export as an asyncio task. Returns
    the initial :class:`BackupJobSnapshot` immediately (HTTP 202).
* ``POST /backup/namespaces/{namespace}/restore``
    Multipart upload of an archive + form fields. The upload is streamed to
    disk and a restore job is kicked off against it. Returns the initial
    snapshot. ``mode`` selects the semantics: ``restore`` requires an empty
    target, ``merge`` reconciles the archive into a namespace that already
    holds data: definitions must be compatible (see ``add_missing`` /
    ``extend_terminologies``), then documents merge under ``on_clash``.
    Admin is asked on ``target_namespace``, or on the URL ``{namespace}``
    when none is given; a ``restore`` or ``merge`` also needs admin on every
    namespace the archive carries, and a ``fresh`` restore given only a
    ``namespace_map`` needs admin on the map's targets alone. The destination
    is the archive's own namespace(s), which only a ``merge``
    (``target_namespace`` for one namespace, ``namespace_map`` for several) or
    a ``fresh`` restore may change. A target the mode cannot honour is refused,
    never silently replaced.
* ``POST /backup/namespaces/{namespace}/validate``
    Verify a namespace's referential, identity and mandatory-field integrity as
    a job. Started automatically after every restore, and available on demand.
* ``GET  /backup/jobs/{job_id}``
    Latest persisted snapshot for a job: read on every namespace whose data
    the job holds (see ``_check_job_permission``).
* ``GET  /backup/jobs/{job_id}/events``
    Server-Sent Events stream of :class:`BackupProgressMessage` envelopes.
    **Guardrail 2:** the wire type is ``BackupProgressMessage``, never
    ``wip_archive.models.ProgressEvent``.
* ``GET  /backup/jobs/{job_id}/download``
    Stream a job's retained archive. Backup jobs: their COMPLETE output,
    to read on every namespace the backup covers. Restore jobs: their input archive —
    valid regardless of job outcome, but it carries the archive's
    namespaces' data, so admin is required on every namespace the job writes
    and every one the archive holds; a fresh restore's input only to the key
    that created the job or a platform admin.
* ``POST /backup/jobs/{job_id}/restore``
    Restore from a job's retained archive without re-uploading it. The new
    restore job gets its OWN archive copy so deleting either job never
    pulls the archive out from under the other. Reading the source job's
    archive needs admin on every namespace whose data it holds (a download
    needs read), and a fresh restore's input only to its creator or a
    platform admin. A merge may be redirected with ``target_namespace`` or
    ``namespace_map``, as on the upload restore.
* ``GET  /backup/jobs``
    List recent jobs the caller can read every namespace of, optionally
    filtered by a namespace whose data they hold and/or status.
* ``DELETE /backup/jobs/{job_id}``
    Delete a terminal job record and its archive, wherever it lives: admin
    on every namespace whose data the job holds.

A platform admin keeps all of these on a job spanning a namespace locked for
deletion, which is otherwise closed to everyone, so a backup taken before the
deletion can still be pulled or removed while it runs.

Archive storage
---------------
Archives durably live in object storage (dedicated bucket) when file storage is
enabled; the local ``$WIP_BACKUP_DIR`` is scratch/staging space. Without
object storage there is no durable-retention promise: restore inputs are deleted at
the job's terminal state and backup outputs are swept once older than
``WIP_BACKUP_RETENTION_HOURS``. See ``services/archive_store.py``.

Multi-worker note
-----------------
The in-process :mod:`asyncio.Queue` in
:mod:`document_store.services.backup_service` carries progress events from a
job's asyncio task to the consumer task that persists each one onto the
``BackupJob`` MongoDB record; it is local to the uvicorn worker that started
the job and is never read by any HTTP endpoint. Both GET /jobs/{job_id} and the SSE stream
read the persisted record (the SSE generator polls it every 500ms), so every
endpoint here works from any worker — no session affinity required.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from beanie.odm.enums import SortDirection
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import StreamingResponse

from wip_auth import (
    UserIdentity,
    check_entity_permission,
    check_namespace_permission,
    get_auth_config,
    is_superadmin,
    require_api_key,
)

from ..models.backup_job import (
    BackupJob,
    BackupJobKind,
    BackupJobSnapshot,
    BackupJobStatus,
    BackupProgressMessage,
    BackupRequest,
    RestoreFromJobRequest,
)
from ..models.restore_provenance import (
    RestoreProvenance,
    RestoreProvenanceItem,
    RestoreProvenanceListResponse,
)
from ..services import backup_service
from ..services.archive_store import (
    BACKEND_MINIO,
    ArchiveStore,
    ArchiveStoreUnavailable,
    archive_lifecycle_hook,
    get_archive_store,
    scratch_path_for,
)
from ..services.file_storage_client import FileStorageNotFoundError
from ..services.file_validation import content_disposition
from ..services.namespace_map import NamespaceMapError, merge_map_targets

# NOTE — GUARDRAIL 1: do not add `import wip_archive` or `from wip_archive ...`
# anywhere in this file. Use the factory helpers in backup_service instead.
# Verification during review:
#   grep -rn "wip_archive" components/document-store/src/document_store/api/
# must return zero hits.

if TYPE_CHECKING:
    from ..services.backup_engine import RestoreRequester

logger = logging.getLogger("document_store.api.backup")

router = APIRouter(prefix="/backup", tags=["Backup"])


def _archive_path_for(job_id: str) -> Path:
    """Scratch/staging path for a job's archive (see archive_store)."""
    return scratch_path_for(job_id)


def _validate_merge_options(
    mode: str,
    *,
    on_clash: str,
    older_versions: str,
    add_missing: bool,
    extend_terminologies: bool,
    drop_stale_reporting: bool,
    align_templates: bool = False,
    carry_retirements: bool = False,
) -> None:
    """Reject options the chosen mode cannot honour.

    Shared by both restore entry points. A merge option silently ignored on a
    plain restore would misrepresent what ran — the caller asked for clash
    handling and got an empty-target insert — so a non-default outside merge
    mode is an error rather than a no-op. ``drop_stale_reporting`` is
    meaningless for a merge: a live namespace's reporting schema is expected
    to hold tables, and dropping it would delete the reporting data the merge
    is adding to.
    """
    if mode != "merge":
        for name, value, default in (
            ("on_clash", on_clash, "skip"),
            ("older_versions", older_versions, "retire"),
            ("add_missing", add_missing, False),
            ("extend_terminologies", extend_terminologies, False),
            ("align_templates", align_templates, False),
            ("carry_retirements", carry_retirements, False),
        ):
            if value != default:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"'{name}' applies to mode='merge' only. Both other "
                        "modes write into an empty namespace, so there is "
                        "nothing for them to clash with."
                    ),
                )
        return

    if on_clash not in ("skip", "overwrite", "newer"):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Invalid on_clash '{on_clash}' — must be 'skip', 'overwrite' "
                "or 'newer'"
            ),
        )
    if older_versions not in ("retire", "keep"):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Invalid older_versions '{older_versions}' — must be 'retire' "
                "or 'keep'"
            ),
        )
    if drop_stale_reporting:
        raise HTTPException(
            status_code=400,
            detail=(
                "'drop_stale_reporting' does not apply to a merge — the target "
                "namespace is live, so its reporting schema is expected to hold "
                "tables, and dropping it would discard the data being merged into."
            ),
        )


def _validate_allow_missing_identity(mode: str, allow_missing_identity: bool) -> None:
    """Reject ``allow_missing_identity`` outside an id-preserving restore.

    Shared by both restore entry points. Only that mode reads the archive's
    registry rows as the restored namespace's identity; honouring the flag
    elsewhere would be a no-op that misrepresents what ran.
    """
    if allow_missing_identity and mode != "restore":
        raise HTTPException(
            status_code=400,
            detail=(
                "allow_missing_identity applies only to mode='restore' — "
                "merge reconciles identity against the live target and "
                "fresh mints new identities, so neither reads the archive's "
                "registry rows the way an id-preserving restore does."
            ),
        )


def _restore_requester(request: Request, identity: UserIdentity) -> RestoreRequester:
    """Who starts this restore, as the engine presents them to the Registry
    when it creates or configures a namespace: with the caller's own
    credential, passed on as it arrived, so the Registry judges the caller.
    An API key and an OIDC login's bearer token are passed on; with auth off
    there is nothing to pass (the Registry runs the same mode). A login the
    auth gateway forwarded has no credential of its own: the gateway hands on
    identity headers and no key, and the request reached this service under the
    app's key, which is not the requester's to lend — so there is none to pass
    on, and the restore cannot create or configure a namespace. That is the
    settled shape rather than a provisional one: an app request is authorized as
    the app, so a gateway-forwarded login brings no user credential here. The
    credential lives only in the job's memory."""
    from ..services.backup_engine import RestoreRequester

    config = get_auth_config()
    credential: dict[str, str] | None = None
    if identity.auth_method == "api_key":
        key = request.headers.get(config.api_key_header)
        # Under the header name it arrived on: the install's services, the
        # Registry included, read the same configured name.
        credential = {config.api_key_header: key} if key else None
    elif identity.auth_method == "jwt":
        bearer = request.headers.get("Authorization")
        credential = {"Authorization": bearer} if bearer else None
    elif identity.auth_method == "none":
        credential = {}
    return RestoreRequester(
        credential=credential,
        platform_admin=identity.has_any_group(list(config.admin_groups)),
        actor=identity.identity_string,
    )


async def _authorize_archive_restore(
    archive_path: Path,
    identity: UserIdentity,
) -> tuple[list[str], str]:
    """Archive-driven restore authorization, shared by BOTH restore entry
    points (upload and restore-from-job) so neither can bypass it.

    In restore mode the archive decides which namespaces get written — it
    may carry several, and admin is required on EVERY one of them; a check
    against only the request's anchor namespace would be a privilege hole.
    Returns those namespace prefixes and the effective target ('' for a
    multi-namespace archive: each namespace restores to itself).

    The namespaces checked are the ones the engine will write: the
    manifest's list, or the zip's own namespaces/ tree when the manifest
    names none (the engine's fallback). Checking only the manifest's list
    let a manifest with an empty list restore the zip's namespaces with no
    check at all.

    A pre-v3 archive is flat (no namespaces/ subtree), so the restore loop
    would read nothing, create the namespace, and report success — an empty
    namespace with no error. Reject it synchronously here, before any job
    or namespace exists. A malformed archive (not a zip, no manifest, a
    manifest that is not JSON or not a valid manifest, an unsafe member
    name) likewise 400s here with a typed message, rather than minting a job
    that fails later inside the engine. So does an archive that names no
    namespace at all. Any other failure to read the archive is a 500: the
    admin check is never skipped because the archive could not be read.
    """
    try:
        manifest, prefixes = backup_service.read_archive_restore_scope(archive_path)
    except backup_service.ArchiveError as exc:
        # GUARDRAIL 1: reference the type via backup_service (which owns the
        # wip_archive import) rather than importing wip_archive here.
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        # The exception text can name this install's scratch paths; it goes
        # to the log, and the caller gets a fixed message.
        logger.exception("Could not read restore archive %s", archive_path)
        raise HTTPException(
            status_code=500,
            detail="Could not read the archive to authorize the restore; "
                   "the service log has the cause",
        ) from exc

    if not manifest.is_v3():
        raise HTTPException(
            status_code=400,
            detail=(
                f"Archive is format {manifest.format_label()} — this "
                "endpoint restores v3 archives. Convert it first: "
                "python -m wip_toolkit.convert_archive OLD.zip NEW.zip"
            ),
        )
    if not prefixes:
        raise HTTPException(
            status_code=400,
            detail=(
                "Archive names no namespace: its manifest lists none and it "
                "has no namespaces/ tree — nothing to restore"
            ),
        )

    # Admin on every namespace the restore will write.
    for ns in prefixes:
        await check_namespace_permission(identity, ns, "admin")
    # Single-namespace archive → that namespace is the target. Multi →
    # each restores to itself; leave target empty so the engine loops.
    effective_target = prefixes[0] if len(prefixes) == 1 else ""

    return prefixes, effective_target


# ---------------------------------------------------------------------------
# POST /backup/namespaces/{namespace}/backup
# ---------------------------------------------------------------------------


@router.post(
    "/namespaces/{namespace}/backup",
    response_model=BackupJobSnapshot,
    status_code=202,
    summary="Start a namespace backup",
)
async def start_backup(
    namespace: str,
    request: BackupRequest,
    identity: UserIdentity = Depends(require_api_key),
) -> BackupJobSnapshot:
    """Kick off a backup of one or more namespaces.

    The URL ``{namespace}`` is the anchor. ``all_namespaces`` backs up every
    registry namespace; ``namespaces`` adds an explicit set alongside the
    anchor. Admin permission is required on every namespace in the resolved set.
    """
    # Parameters of the retired toolkit export path. The direct backup engine
    # always includes term relations, carries synonyms inside registry
    # entries, has no template filter, no dry-run walk, and no latest-only
    # version filter. Silently ignoring any of these would make the archive
    # contents differ from what the caller asked for (template_prefixes and
    # latest_only especially: the caller expects a filtered export and gets
    # everything — latest_only even stamped the manifest as latest-only while
    # the archive carried every version), so reject loudly.
    _dead_backup_fields = (
        ("skip_closure", request.skip_closure),
        ("skip_synonyms", request.skip_synonyms),
        ("template_prefixes", request.template_prefixes is not None),
        ("dry_run", request.dry_run),
        ("latest_only", request.latest_only),
        # include_inactive joined the club later: its status filter matched a
        # status no persisted entity ever carried, so it never excluded
        # anything — backups always include every entity in every status.
        ("include_inactive", request.include_inactive),
    )
    for _dead_name, _dead_set in _dead_backup_fields:
        if _dead_set:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"'{_dead_name}' is not supported by the backup engine — "
                    "it is a retired parameter with no effect (the request "
                    "model's field description carries each field's story). "
                    "Remove it from the request."
                ),
            )

    # Resolve the namespace set.
    if request.all_namespaces:
        ns_list = await backup_service.list_all_namespaces()
    elif request.namespaces:
        ns_list = list(dict.fromkeys([namespace, *request.namespaces]))
    else:
        ns_list = [namespace]

    if not ns_list:
        raise HTTPException(status_code=400, detail="No namespaces resolved to back up.")

    # Admin on every namespace in the set (the anchor was implied by the URL).
    for ns in ns_list:
        await check_namespace_permission(identity, ns, "admin")

    get_archive_store().sweep_expired_scratch()

    job_id = f"bkp-{uuid.uuid4().hex[:16]}"
    archive_path = _archive_path_for(job_id)
    options = request.model_dump()

    job = BackupJob(
        job_id=job_id,
        kind=BackupJobKind.BACKUP,
        namespace=namespace,
        namespaces=ns_list,
        archive_path=str(archive_path),
        options=options,
        created_by=identity.identity_string if hasattr(identity, "identity_string") else str(identity),
    )
    await job.insert()

    runner = backup_service.make_direct_backup_runner(
        namespaces=ns_list,
        archive_path=archive_path,
        options=options,
    )
    try:
        await backup_service.start_async_job(
            job_id, runner, on_event=archive_lifecycle_hook(job_id)
        )
    except ValueError as exc:  # duplicate in this worker
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return BackupJobSnapshot.from_job(job)


# ---------------------------------------------------------------------------
# POST /backup/namespaces/{namespace}/restore
# ---------------------------------------------------------------------------


@router.post(
    "/namespaces/{namespace}/restore",
    response_model=BackupJobSnapshot,
    status_code=202,
    summary="Restore a namespace from an uploaded archive",
)
async def start_restore(
    namespace: str,
    http_request: Request,
    archive: UploadFile = File(..., description="Backup archive (.zip) to restore"),
    mode: str = Form(
        "restore",
        description=(
            "'restore' requires an empty target and inserts everything, "
            "preserving every id. 'merge' takes the archive as a delta "
            "against an existing, possibly non-empty namespace, preserving "
            "ids and resolving what the target already holds by the on_clash "
            "policy. 'fresh' keeps nothing: every entity is registered anew "
            "with a Registry-minted id and every reference is rewritten, "
            "which is what lets a namespace be restored beside the one it "
            "came from."
        ),
    ),
    target_namespace: str | None = Form(
        None,
        description=(
            "Where to write. Honoured or refused, never ignored: a plain "
            "'restore' writes each archived namespace to itself and refuses "
            "a different target (an id-preserving restore cannot re-namespace "
            "data); a 'merge' of a single-namespace archive writes into this "
            "namespace; a 'fresh' restore requires this or namespace_map, "
            "since it places new identities. A multi-namespace archive takes "
            "no target here — redirect its namespaces with namespace_map."
        ),
    ),
    namespace_map: str | None = Form(
        None,
        description=(
            "Merge and fresh only — JSON object mapping EVERY archived "
            "namespace to a destination, e.g. {\"kb\": \"kb2\", "
            "\"library\": \"library2\"}. A merge keeps every canonical id and "
            "writes each namespace into its own target, rewriting the rows and "
            "their references to carry the new name; the target must exist, and "
            "the archive's ids must be free on this install. One destination "
            "per source: folding two namespaces into one is what a fresh "
            "restore does. A fresh restore needs the map for a "
            "multi-namespace archive (there is no implicit default: an "
            "unmapped namespace restored to its old name would collide with "
            "the live original), and there several sources may share one "
            "target. In fresh mode a target may equal its source name only "
            "when that namespace is empty or absent."
        ),
    ),
    on_clash: str = Form(
        "skip",
        description=(
            "Merge only — what to do when the target already holds a "
            "document's identity. 'skip' (default) keeps the target's "
            "version; 'overwrite' appends the archive's latest version on "
            "top of the target's head, preserving both histories; 'newer' "
            "does the same but only where the archive's copy was updated "
            "more recently, keeping the target's on a tie."
        ),
    ),
    older_versions: str = Form(
        "retire",
        description=(
            "Merge only — when 'overwrite' or 'newer' appends the archive's "
            "version on top of the target's, what happens to the target's "
            "older versions. 'retire' (default) soft-deletes them, as a normal "
            "write does; 'keep' leaves them active, so the document has "
            "several active versions."
        ),
    ),
    add_missing: bool = Form(
        False,
        description=(
            "Merge only — insert terminologies and templates the target does "
            "not have. Without it, a definition the target lacks refuses the "
            "merge: changing a live namespace's definitions is an active "
            "decision, never a side effect of restoring data into it."
        ),
    ),
    extend_terminologies: bool = Form(
        False,
        description=(
            "Merge only — add terms the target's terminology is missing, "
            "and give the target's copy of an active term the names only the "
            "archive's copy has; a target term that is not active (deprecated "
            "or inactive) gains none, and a term the archive retired gives "
            "none. "
            "Separate from add_missing on purpose: allowing new vocabulary "
            "entries is not the same decision as allowing new schemas."
        ),
    ),
    align_templates: bool = Form(
        False,
        description=(
            "Merge only — match templates by value instead of by version "
            "number. Only the versions the arriving documents use are "
            "decided (with the versions those name); the rest are history, "
            "never judged. Each decided version maps onto the target "
            "version whose schema can take its documents, documents are "
            "re-pinned to it, and documents no target version can take are "
            "listed and not merged. For an archive from another install, "
            "whose version numbers do not line up with the target's. A "
            "template that is the same on both sides (one install minted it) "
            "is matched by version number, as without the option."
        ),
    ),
    carry_retirements: bool = Form(
        False,
        description=(
            "Merge only — retire the target's active terms that the archive "
            "has retired, with the archive's reason and replacement. Without "
            "it they stay active and are reported as kept: deprecating a "
            "live term is a change to the target's definitions, which a "
            "merge makes only when asked to."
        ),
    ),
    skip_documents: bool = Form(False),
    skip_files: bool = Form(False),
    batch_size: int = Form(500, ge=1, le=500),
    continue_on_error: bool = Form(False),
    dry_run: bool = Form(
        False,
        description=(
            "Run every precondition (archive format, empty targets, "
            "reporting schema) and report what would be restored, without "
            "writing anything."
        ),
    ),
    drop_stale_reporting: bool = Form(
        False,
        description=(
            "When the target namespace's reporting schema already holds "
            "tables (stale data that would shadow the restore), drop it "
            "before restoring. Without this flag such a restore refuses."
        ),
    ),
    allow_missing_identity: bool = Form(
        False,
        description=(
            "Restore only — proceed even when the archive carries entity "
            "rows but no registry identity rows (e.g. a CLI export made "
            "with --skip-synonyms). Without this flag such a restore "
            "refuses, because the restored namespace would fail every "
            "id-based read while looking healthy on list surfaces."
        ),
    ),
    drop_unresolved_edges: bool = Form(
        False,
        description=(
            "Drop edge documents (templates with usage 'relationship') whose source_ref or target_ref points at a document that is neither in the archive nor on this install. They are not restored, with all their versions, and the job result and the restore provenance list each one. Without it they are restored with the archived id. Plain reference fields always keep their value; references that do not resolve are listed either way. A merge refuses unresolved references, so for a merge this is what lets such edges be left out."
        ),
    ),
    allow_failed_verify: bool = Form(
        False,
        description=(
            "Restore an archive whose own verification failed. An archive written by an archive transform records the transform's verify result in its derived_from chain; when the newest step's verdict is 'fail', the archive is known to be broken and every restore mode (restore, merge, fresh, dry runs included) refuses it unless this is set. Then the restore proceeds with a warning, and the restore provenance records accepted_failed_verify. Other derived archives restore with a warning either way."
        ),
    ),
    identity: UserIdentity = Depends(require_api_key),
) -> BackupJobSnapshot:
    """Upload an archive and restore it.

    Admin is asked on ``target_namespace``, or on the URL ``namespace`` when
    none is given; a ``restore`` or ``merge`` also needs admin on every
    namespace the archive carries, and a ``fresh`` restore given only a
    ``namespace_map`` needs admin on the map's targets alone (the URL
    ``namespace`` then gates nothing). The URL ``namespace`` is not the
    destination. The destination is the archive's own namespace(s): a plain
    ``restore`` writes each one to itself and refuses a ``target_namespace``
    that differs; a ``merge`` may be redirected — ``target_namespace`` for a
    single-namespace archive, ``namespace_map`` to give each namespace of a
    multi-namespace archive its own target; a ``fresh`` restore needs
    ``target_namespace`` or ``namespace_map``. An explicit target is honoured
    or refused, never replaced.

    The archive is streamed to disk at ``$WIP_BACKUP_DIR/{job_id}.zip`` so
    multi-GB uploads don't buffer in RAM.

    One restore or merge, of any mode, runs at a time on an instance: while
    another one is running this answers 409 naming it, and keeps nothing of
    the upload. A dry run writes nothing and is not held back.
    """
    effective_target = target_namespace or namespace
    # A fresh restore given only a namespace_map writes the map's targets,
    # each admin-checked as the map is parsed. The URL namespace is asked
    # only when the map names it as a target, through that same check.
    if not (mode == "fresh" and namespace_map is not None and not target_namespace):
        await check_namespace_permission(identity, effective_target, "admin")

    if mode not in ("restore", "merge", "fresh"):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Invalid mode '{mode}' — must be 'restore', 'merge' or 'fresh'"
            ),
        )

    parsed_namespace_map = await _parse_namespace_map(namespace_map, mode, identity)
    _require_fresh_target(mode, target_namespace, parsed_namespace_map)
    _validate_merge_options(
        mode,
        on_clash=on_clash,
        older_versions=older_versions,
        add_missing=add_missing,
        extend_terminologies=extend_terminologies,
        drop_stale_reporting=drop_stale_reporting,
        align_templates=align_templates,
        carry_retirements=carry_retirements,
    )
    _validate_allow_missing_identity(mode, allow_missing_identity)
    _refuse_retired_restore_options(continue_on_error=continue_on_error)

    get_archive_store().sweep_expired_scratch()

    job_id = f"rst-{uuid.uuid4().hex[:16]}"
    archive_path = _archive_path_for(job_id)
    await _stream_upload(archive, archive_path, job_id)
    archive_size = archive_path.stat().st_size

    prefixes, effective_target = await _authorize_restore_targets(
        mode, archive_path, identity, target_namespace, effective_target,
        map_only=parsed_namespace_map is not None and not target_namespace,
        namespace_map=parsed_namespace_map,
    )

    options = {
        "mode": mode,
        "target_namespace": _engine_target_namespace(
            mode, effective_target, parsed_namespace_map
        ),
        "namespace_map": parsed_namespace_map,
        "on_clash": on_clash,
        "older_versions": older_versions,
        "add_missing": add_missing,
        "extend_terminologies": extend_terminologies,
        "align_templates": align_templates,
        "carry_retirements": carry_retirements,
        "skip_documents": skip_documents,
        "skip_files": skip_files,
        "batch_size": batch_size,
        "continue_on_error": continue_on_error,
        "dry_run": dry_run,
        "drop_stale_reporting": drop_stale_reporting,
        "allow_missing_identity": allow_missing_identity,
        "drop_unresolved_edges": drop_unresolved_edges,
        "allow_failed_verify": allow_failed_verify,
    }
    write_targets, job_namespace = _restore_write_targets(
        mode, parsed_namespace_map, target_namespace, effective_target, prefixes, namespace,
    )

    job = BackupJob(
        job_id=job_id,
        kind=BackupJobKind.RESTORE,
        namespace=job_namespace,
        namespaces=write_targets,
        source_namespaces=prefixes,
        archive_path=str(archive_path),
        archive_size=archive_size,
        options=options,
        created_by=identity.identity_string if hasattr(identity, "identity_string") else str(identity),
    )
    try:
        await backup_service.insert_restore_job(job)
    except backup_service.RestoreAlreadyRunningError as exc:
        archive_path.unlink(missing_ok=True)
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    runner = backup_service.make_direct_restore_runner(
        archive_path=archive_path,
        options=options,
        job_id=job_id,
        requester=_restore_requester(http_request, identity),
    )
    try:
        await backup_service.start_async_job(
            job_id, runner, on_event=archive_lifecycle_hook(job_id)
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return BackupJobSnapshot.from_job(job)


def _validate_namespace_map_mode(mode: str, has_namespace_map: bool) -> None:
    """Reject a ``namespace_map`` outside the modes that can redirect.

    Shared by both restore entry points. A plain restore inserts the archived
    rows verbatim and they carry their namespace in their entities and
    composite keys, so a destination it would have to re-namespace them into
    is not something it can honour — accepting the parameter there would run a
    restore into the archive's own namespaces while reporting a map the restore
    never applied.
    """
    if not has_namespace_map or mode != "restore":
        return
    raise HTTPException(
        status_code=400,
        detail=(
            "namespace_map redirects where the archived namespaces are "
            "written, and mode='restore' writes each to itself — an "
            "id-preserving restore cannot re-namespace data. Merge it "
            "(mode=merge) or restore a copy with new ids (mode=fresh)."
        ),
    )


async def _parse_namespace_map(
    namespace_map: str | None, mode: str, identity: UserIdentity,
) -> dict[str, str] | None:
    """The restore's {source: target} map, checked: JSON, a non-empty object
    of strings, and admin on every target it names.

    A merge and a fresh restore take it — both can write an archived
    namespace somewhere other than its own name; a plain restore cannot
    (``_validate_namespace_map_mode``).
    """
    if namespace_map is None:
        return None
    _validate_namespace_map_mode(mode, True)
    try:
        parsed_namespace_map = json.loads(namespace_map)
    except json.JSONDecodeError as e:
        raise HTTPException(
            status_code=400,
            detail=f"namespace_map is not valid JSON: {e}",
        ) from e
    except RecursionError:
        # Nesting deeper than the decoder's recursion limit is refused like
        # any other malformed namespace_map, not answered as a server error.
        raise HTTPException(
            status_code=400, detail="namespace_map is nested too deeply",
        ) from None
    if not _is_namespace_map(parsed_namespace_map):
        raise HTTPException(
            status_code=400,
            detail=(
                "namespace_map must be a non-empty JSON object of "
                "{source: target} strings"
            ),
        )
    checked: dict[str, str] = parsed_namespace_map
    # Every mapped target is written to — each one needs admin.
    for target in set(checked.values()):
        await check_namespace_permission(identity, target, "admin")
    return checked


def _is_namespace_map(value: Any) -> bool:
    """A non-empty JSON object of {source: target} strings, no target empty."""
    return isinstance(value, dict) and bool(value) and all(
        isinstance(k, str) and isinstance(v, str) and v for k, v in value.items()
    )


def _require_fresh_target(
    mode: str, target_namespace: str | None, namespace_map: dict[str, str] | None,
) -> None:
    if mode == "fresh" and not target_namespace and not namespace_map:
        raise HTTPException(
            status_code=400,
            detail=(
                "mode='fresh' mints new identities, so it must be told where "
                "to put them: pass target_namespace (single-namespace "
                "archive) or namespace_map."
            ),
        )


def _refuse_retired_restore_options(*, continue_on_error: bool) -> None:
    """Parameter of the retired toolkit import path. The direct restore engine
    has no per-item error tolerance; silently ignoring a request for it would
    misrepresent what the restore did, so a request that sets it is rejected
    outright. (register_synonyms, the other retired param, was removed
    entirely: fresh means fresh — a restored copy is severed from its source,
    and old→new id back-ties contradict that ruling.)"""
    for dead_name, dead_value in (("continue_on_error", continue_on_error),):
        if dead_value:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"'{dead_name}' is not supported by the restore engine — "
                    "it belonged to the retired toolkit import path and has "
                    "no effect. Remove it from the request."
                ),
            )


async def _stream_upload(archive: UploadFile, archive_path: Path, job_id: str) -> None:
    """Stream the upload to disk without buffering the whole thing in memory;
    a failed or aborted write (the request cancelled mid-upload included)
    leaves no file behind."""
    try:
        with archive_path.open("wb") as fh:
            while True:
                chunk = await archive.read(1024 * 1024)  # 1 MiB
                if not chunk:
                    break
                fh.write(chunk)
    except Exception as exc:
        archive_path.unlink(missing_ok=True)
        logger.exception("Failed to stream restore upload for %s", job_id)
        raise HTTPException(status_code=500, detail=f"Upload failed: {exc}") from exc
    except BaseException:
        archive_path.unlink(missing_ok=True)
        raise
    finally:
        await archive.close()


async def _authorize_restore_targets(
    mode: str,
    archive_path: Path,
    identity: UserIdentity,
    target_namespace: str | None,
    effective_target: str,
    *,
    map_only: bool = False,
    namespace_map: dict[str, str] | None = None,
) -> tuple[list[str], str]:
    """Admin on the namespaces the restore writes, and the target it writes
    to. Returns (the archive's prefixes, the effective target); a refusal
    removes the uploaded archive."""
    if mode == "fresh":
        # A fresh restore reads the archive but writes only to the target, so
        # admin there is the permission that matters — requiring it on the
        # source namespaces would demand rights over an instance the caller
        # may have nothing to do with. Given only a namespace_map, its
        # targets are what it writes, admin-checked as the map was parsed.
        if not map_only:
            try:
                await check_namespace_permission(identity, effective_target, "admin")
            except HTTPException:
                archive_path.unlink(missing_ok=True)
                raise
        return [], effective_target
    try:
        prefixes, effective_target = await _authorize_archive_restore(
            archive_path, identity
        )
        # A merge honors the caller's redirect. _authorize_archive_restore
        # resolves the target from the ARCHIVE (correct for restore,
        # where every namespace restores to itself) — for merge that
        # silently replaced the caller's target with the archive's source,
        # so "merge into scratch-ns" executed against the live source
        # namespace instead, and the engine's whole redirect path
        # (namespace rewrite, composite-key rehash, ids-must-be-free) was
        # unreachable from the API.
        _check_restore_redirect(mode, target_namespace, prefixes, namespace_map)
        if mode == "merge":
            effective_target = await _authorize_merge_targets(
                identity, prefixes, target_namespace, namespace_map
            )
    except HTTPException:
        archive_path.unlink(missing_ok=True)
        raise
    return prefixes, effective_target


async def _authorize_merge_targets(
    identity: UserIdentity,
    prefixes: list[str],
    target_namespace: str | None,
    namespace_map: dict[str, str] | None,
) -> str:
    """Admin on every namespace a redirected merge WRITES, and the single
    destination to record on the job.

    ``_authorize_archive_restore`` gates the namespaces the archive carries —
    right for a merge into itself, where those are the namespaces written. A
    redirect writes elsewhere, so each destination needs admin too; without it
    "merge into scratch-ns" would need rights over the source alone and could
    write into a namespace the caller does not own.

    The returned name is the destination when there is exactly one (a
    single-namespace archive); '' when the archive's pairs each go to their own
    target, where no single namespace is the destination. Unredirected, that is
    the archive's own naming, which is what it returns then. Either way it is
    the JOB's destination: a merge given a map tells the engine where it writes
    through the map alone (``_engine_target_namespace``).
    """
    if target_namespace:
        await check_namespace_permission(identity, target_namespace, "admin")
        return target_namespace
    if namespace_map:
        for target in set(namespace_map.values()):
            await check_namespace_permission(identity, target, "admin")
        return namespace_map[prefixes[0]] if len(prefixes) == 1 else ""
    return prefixes[0] if len(prefixes) == 1 else ""


def _check_merge_namespace_map(
    prefixes: list[str],
    target_namespace: str | None,
    namespace_map: dict[str, str],
) -> None:
    """A merge's map must name each archived namespace, and nothing else, and
    no two of them the same destination.

    The rules are the engine's (``merge_map_targets``), run here too rather
    than restated: two copies drift, and they already key off different values
    — this one sees what the caller sent, the engine sees what the door
    settled on. Refusing on the door answers a bad map with a 400 before a job
    exists. What it saves is the job record and the plan, not the upload: the
    archive is on disk by the time the manifest is read.
    """
    try:
        merge_map_targets(prefixes, target_namespace or "", namespace_map)
    except NamespaceMapError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _check_restore_redirect(
    mode: str,
    target_namespace: str | None,
    prefixes: list[str],
    namespace_map: dict[str, str] | None = None,
) -> None:
    """The targets a restore or merge cannot honour, refused before a job
    exists."""
    if mode == "merge" and namespace_map:
        _check_merge_namespace_map(prefixes, target_namespace, namespace_map)
    if target_namespace and len(prefixes) > 1:
        # The engine would refuse this too, but only after a job
        # exists; refusing here turns a silent self-restore or
        # self-merge of live namespaces into an immediate, visible
        # error.
        raise HTTPException(
            status_code=400,
            detail=(
                "target_namespace is not supported for a "
                f"multi-namespace archive in {mode} mode — each "
                "namespace is written to itself (omit "
                "target_namespace), or split the archive."
            ),
        )
    if (
        mode == "restore" and target_namespace and prefixes
        and target_namespace != prefixes[0]
    ):
        # A plain restore preserves every id, and the archived
        # entities and composite keys embed the source namespace, so
        # it cannot write them anywhere else. The manifest used to
        # replace the caller's target silently, writing into a
        # namespace the caller never named.
        raise HTTPException(
            status_code=400,
            detail=(
                f"target_namespace '{target_namespace}' differs from "
                f"the archive's namespace '{prefixes[0]}' — an "
                "id-preserving restore cannot re-namespace data. "
                "Restore to the archive's own namespace (omit "
                "target_namespace), merge it into the namespace you "
                "want (mode=merge), or restore a copy with new ids "
                "(mode=fresh)."
            ),
        )


def _engine_target_namespace(
    mode: str, effective_target: str, namespace_map: dict[str, str] | None
) -> str:
    """Where the ENGINE is told to write, as distinct from what the job records.

    A merge given a ``namespace_map`` carries its destinations in the map, and
    the engine reads the map as that mode's whole answer: forwarding the one
    destination the door derived from it (a single-namespace archive's) as
    ``target_namespace`` beside the map would reach the engine as the competing
    pair of parameters it refuses, so a request that names every pair fails
    with a message about a parameter its caller never sent. The destination
    still belongs on the job record — that is what sync and validation read.
    """
    if mode == "merge" and namespace_map:
        return ""
    return effective_target


def _restore_write_targets(
    mode: str,
    namespace_map: dict[str, str] | None,
    target_namespace: str | None,
    effective_target: str,
    prefixes: list[str],
    namespace: str,
) -> tuple[list[str], str]:
    """The namespaces a restore writes, and the one its job record names.

    A fresh restore WRITES to the resolved targets, not to the archive's
    namespaces. The job record must say so, because the post-restore
    automation (batch sync, validation) derives its scope from the job: a
    map-only fresh restore that recorded the URL path param here synced and
    "validated healthy" the SOURCE namespace while the target went unchecked
    — a green verdict about the wrong namespace (CASE-745). A merge given a
    namespace_map redirects the same way and reads the same rule. An
    unredirected restore or merge keeps the archive-prefixes semantics: it
    writes to the archived namespaces.
    """
    if mode == "fresh":
        write_targets = (
            list(dict.fromkeys(namespace_map.values()))
            if namespace_map
            else [effective_target]
        )
        return write_targets, write_targets[0]
    if mode == "merge" and target_namespace:
        # A redirected merge writes to the caller's target, not the archive's
        # namespace — same reasoning as fresh above: sync and validation
        # derive their scope from the job record.
        return [effective_target], effective_target
    if mode == "merge" and namespace_map:
        # Every pair redirects to its own target; the job record names the
        # namespaces the data landed in, for the same reason as above. With
        # several of them there is no single destination, and the URL
        # namespace stays the job's name, as for a multi-namespace self-merge.
        return list(dict.fromkeys(namespace_map.values())), effective_target or namespace
    # The manifest's prefixes are the namespaces this restore writes; a
    # single-namespace archive derives prefixes == [effective_target], so
    # this one expression covers both the single- and multi-namespace
    # paths. _authorize_archive_restore refuses an archive that names no
    # namespace, so prefixes is never empty here. The job's scalar name is
    # the target, or the URL ``namespace`` for a multi-namespace archive
    # (effective_target ''): each archived namespace restores into itself,
    # so no single one of them IS the job.
    return prefixes, effective_target or namespace


# ---------------------------------------------------------------------------
# POST /backup/namespaces/{namespace}/validate
# ---------------------------------------------------------------------------


@router.post(
    "/namespaces/{namespace}/validate",
    response_model=BackupJobSnapshot,
    status_code=202,
    summary="Verify a namespace's referential, identity and mandatory-field integrity",
)
async def start_validation(
    namespace: str,
    check_term_refs: bool = Query(
        True,
        description=(
            "Check term references. One cached lookup per distinct term, so "
            "the cost scales with vocabulary size rather than document count."
        ),
    ),
    check_identity: bool = Query(
        True,
        description=(
            "Recompute each document's identity hash from its own data and "
            "compare it to the stored one."
        ),
    ),
    limit: int = Query(
        0, ge=0, description="Stop after this many documents (0 = all)"
    ),
    identity: UserIdentity = Depends(require_api_key),
) -> BackupJobSnapshot:
    """Check that a namespace's data is internally consistent.

    Every reference resolves — template, term, document, file — every
    document's stored identity hash still matches its own content, each
    document's current version has a value for every field its pinned
    template version declares mandatory (nested objects and array items
    against their own pinned versions), and no `document_id` is held by two
    namespaces. This is the
    referential twin of reporting-sync's parity check: that one compares
    MongoDB against PostgreSQL, this one compares MongoDB against itself.

    It matters most after a restore, which writes with `insert_many` and
    validates nothing (deliberately — per-record validation while writing
    would undo the bulk write path that makes restore fast). A restore starts
    one of these per restored namespace automatically and records the job ids
    on its own record; this endpoint is the same check on demand.

    Findings do not fail the job. The check ran and its answer is the
    deliverable: the job completes, `result.status` is healthy / warning /
    error / incomplete (a check could not run because a store did not
    answer), and `result.issues` carries a capped sample. A check these
    parameters switched off is named in `result.summary.checks_disabled` —
    the record then says what the run never looked at.
    """
    await check_namespace_permission(identity, namespace, "read")

    job_id = f"val-{uuid.uuid4().hex[:16]}"
    options = {
        "check_term_refs": check_term_refs,
        "check_identity": check_identity,
        "limit": limit,
    }
    job = BackupJob(
        job_id=job_id,
        kind=BackupJobKind.VALIDATE,
        namespace=namespace,
        namespaces=[namespace],
        options=options,
        created_by=identity.identity_string if hasattr(identity, "identity_string") else str(identity),
    )
    await job.insert()

    runner = backup_service.make_validation_runner(job_id, namespace, options)
    try:
        await backup_service.start_async_job(job_id, runner)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return BackupJobSnapshot.from_job(job)


# ---------------------------------------------------------------------------
# GET /backup/jobs/{job_id}
# ---------------------------------------------------------------------------


# The 410 for an archive that is no longer retained. The clause keys on where
# the job's archive lives, not on the install's storage mode: an archive whose
# bucket upload failed is kept in scratch, and its job keeps the local backend.
def _archive_gone(job: BackupJob) -> str:
    if job.archive_backend == BACKEND_MINIO:
        return (
            "Archive no longer retained. With file storage enabled, archives "
            "stay in the bucket until removed there (a bucket lifecycle rule "
            "or a manual removal)."
        )
    return (
        "Archive no longer retained. This job's archive was on the scratch "
        "filesystem: restore inputs are deleted when the job finishes on an "
        "install without file storage, and anything still in scratch is swept "
        "after the retention window."
    )


async def _materialize(
    store: ArchiveStore, src: BackupJob, new_job_id: str, object_copied: bool,
) -> Path:
    """The new restore job's own archive copy. On failure nothing is left:
    an object copy that landed before the download failed would have no job
    record to own it, and would stay in the bucket for good. A source that
    vanished since the retention check (another job's scratch sweep, an
    object removed from the bucket) is the 410 that check gives, not a bare
    500."""
    try:
        return await store.materialize_for_restore(src, new_job_id)
    except (FileNotFoundError, FileStorageNotFoundError) as e:
        await store.discard_materialized(new_job_id, object_copied)
        raise HTTPException(status_code=410, detail=_archive_gone(src)) from e
    except Exception:
        await store.discard_materialized(new_job_id, object_copied)
        raise


async def _archive_retained(store: ArchiveStore, job: BackupJob) -> bool:
    """Whether the job's archive is still retained; 503 when the object
    store cannot say, so an outage never reads as "no longer retained"."""
    try:
        return await store.archive_exists(job)
    except ArchiveStoreUnavailable as e:
        raise HTTPException(
            status_code=503, detail=f"Archive storage unavailable — {e}; retry shortly",
        ) from e


async def _check_job_permission(
    identity: UserIdentity,
    job: BackupJob,
    permission: Literal["read", "write", "admin"],
    *,
    archive_access: bool = False,
) -> None:
    """`permission` on every namespace whose data the job holds, not just its
    anchor.

    A backup or restore job may cover several namespaces: a read key on the
    anchor alone would otherwise read the others' data out of the archive,
    and an admin of the anchor alone could delete everyone's backup. The
    namespaces are the ones it writes or exports (`namespaces`) and, for an
    uploaded restore or merge, the archive's own (`source_namespaces`): a
    merge redirected into another namespace records only that target, while
    its retained input is the sources' full export, and creating it already
    required admin on them.

    A fresh restore's sources are often namespaces of another install, on
    which nobody here holds rights. Its retained input is the sources' data
    all the same, so ``archive_access`` (downloading it, deleting it) is
    further limited to the key that created the job and platform admins.
    A namespace the caller cannot read answers exactly as a missing job does
    (404, "Backup job <id> not found"), so the refusal does not confirm that
    the job exists; one it can read but lacks ``permission`` on answers 403.

    A platform admin is admin on every namespace but one locked for
    deletion, which the Registry closes to everyone. This job API is the
    exception, for jobs of either kind: a job spanning a locked namespace
    (an instance-wide backup taken before the deletion, or a restore into
    it) stays readable, downloadable and deletable by a platform admin, or
    no one could reach it until the deletion ends. The Registry is still
    asked, so an outage stays a 503.
    """
    superadmin = is_superadmin(identity)
    for ns in dict.fromkeys([*(job.namespaces or [job.namespace]), *job.source_namespaces]):
        try:
            await check_entity_permission(
                identity, ns, permission, not_found=f"Backup job {job.job_id} not found",
            )
        except HTTPException as exc:
            # The Registry answers a platform admin "none" (a 404) only on a
            # namespace locked for deletion.
            if not (superadmin and exc.status_code == 404):
                raise
    if archive_access and _is_fresh_restore(job) and not (
        job.created_by == identity.identity_string or is_superadmin(identity)
    ):
        raise HTTPException(status_code=404, detail=f"Backup job {job.job_id} not found")


def _is_fresh_restore(job: BackupJob) -> bool:
    return job.kind == BackupJobKind.RESTORE and (job.options or {}).get("mode") == "fresh"


@router.get(
    "/jobs/{job_id}",
    response_model=BackupJobSnapshot,
    summary="Get the current state of a job (backup, restore, validation or import)",
)
async def get_job(
    job_id: str,
    identity: UserIdentity = Depends(require_api_key),
) -> BackupJobSnapshot:
    job = await BackupJob.find_one(BackupJob.job_id == job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Backup job {job_id} not found")
    await _check_job_permission(identity, job, "read")
    return BackupJobSnapshot.from_job(job)


# ---------------------------------------------------------------------------
# GET /backup/jobs — list
# ---------------------------------------------------------------------------


@router.get(
    "/provenance",
    response_model=RestoreProvenanceListResponse,
    summary="A namespace's restore history",
    description=(
        "Every restore that wrote into the namespace, oldest first: the "
        "restore job, mode (restore, remap or merge), the archive's digest "
        "and source, its transform chain (derived_from), and the validation "
        "job that checked the result. Records marked inherited arrived with "
        "an archive and describe restores of an earlier copy. An empty list "
        "means no restore has written into the namespace."
    ),
)
async def list_restore_provenance(
    namespace: str = Query(..., description="Namespace whose restore history to read"),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=1000, description="Items per page (max 1000)"),
    identity: UserIdentity = Depends(require_api_key),
) -> RestoreProvenanceListResponse:
    await check_namespace_permission(identity, namespace, "read")
    query = RestoreProvenance.find(RestoreProvenance.namespace == namespace)
    total = await query.count()
    rows = await (
        RestoreProvenance.find(RestoreProvenance.namespace == namespace)
        .sort([("at", SortDirection.ASCENDING), ("_id", SortDirection.ASCENDING)])
        .skip((page - 1) * page_size)
        .limit(page_size)
        .to_list()
    )
    return RestoreProvenanceListResponse(
        items=[
            RestoreProvenanceItem.model_validate(row.model_dump(exclude={"id", "revision_id"}))
            for row in rows
        ],
        total=total,
        page=page,
        page_size=page_size,
        pages=(total + page_size - 1) // page_size,
    )


@router.get(
    "/jobs",
    response_model=list[BackupJobSnapshot],
    summary="List recent jobs (backup, restore, validation, import)",
)
async def list_jobs(
    namespace: str | None = Query(
        None,
        description="Only jobs holding this namespace's data: their anchor, a "
                    "namespace they span, or an archive source of a restore",
    ),
    status: BackupJobStatus | None = Query(None, description="Filter by status"),
    limit: int = Query(50, ge=1, le=500),
    identity: UserIdentity = Depends(require_api_key),
) -> list[BackupJobSnapshot]:
    query: dict = {}
    if namespace is not None:
        # Every namespace the permission check covers, not the anchor alone:
        # a job spanning the namespace is listed under it.
        query["$or"] = [
            {"namespace": namespace},
            {"namespaces": namespace},
            {"source_namespaces": namespace},
        ]
    if status is not None:
        query["status"] = status
    cursor = BackupJob.find(query).sort([("created_at", SortDirection.DESCENDING)]).limit(limit)
    jobs = await cursor.to_list()
    # Only jobs the caller can read every namespace of (cheap for small limits).
    allowed: list[BackupJob] = []
    for job in jobs:
        try:
            await _check_job_permission(identity, job, "read")
        except HTTPException as exc:
            # A refusal hides the job; an authorization outage (503) fails
            # the listing rather than reading as "nothing you may see".
            if exc.status_code in (403, 404):
                continue
            raise
        allowed.append(job)
    return [BackupJobSnapshot.from_job(j) for j in allowed]


# ---------------------------------------------------------------------------
# GET /backup/jobs/{job_id}/events — SSE
# ---------------------------------------------------------------------------


async def _sse_stream(job_id: str) -> AsyncIterator[bytes]:
    """Yield Server-Sent Events for a backup/restore job.

    Strategy: emit an initial snapshot immediately, then poll the persisted
    ``BackupJob`` record every 500ms and yield a new event whenever anything
    visible changes (status, phase, percent, message). Polling avoids the
    need for the same uvicorn worker that started the job to also serve the
    SSE — which matters in multi-worker deployments. The latency penalty is
    ~500ms, well below human perception for a minute-scale backup.

    Terminates when the job reaches a terminal status (complete or failed)
    or disappears.
    """
    last_signature: tuple | None = None
    terminal = {BackupJobStatus.COMPLETE, BackupJobStatus.FAILED}
    # Send initial keep-alive comment so clients know the stream is live.
    yield b": connected\n\n"

    while True:
        job = await BackupJob.find_one(BackupJob.job_id == job_id)
        if job is None:
            msg = {"error": f"Backup job {job_id} not found"}
            yield f"event: error\ndata: {json.dumps(msg)}\n\n".encode()
            return

        signature = (job.status, job.phase, job.percent, job.message)
        if signature != last_signature:
            envelope = BackupProgressMessage(
                job_id=job.job_id,
                status=job.status,
                phase=job.phase,
                percent=job.percent,
                message=job.message,
                current=None,
                total=None,
                details=None,
            )
            payload = envelope.model_dump_json()
            yield f"event: progress\ndata: {payload}\n\n".encode()
            last_signature = signature

        if job.status in terminal:
            return

        await asyncio.sleep(0.5)


@router.get(
    "/jobs/{job_id}/events",
    summary="Server-Sent Events stream of job progress",
)
async def stream_job_events(
    job_id: str,
    identity: UserIdentity = Depends(require_api_key),
) -> StreamingResponse:
    """SSE stream of :class:`BackupProgressMessage` envelopes for a job.

    Wire format
    -----------
    The ``data:`` payload of every ``progress`` event is a JSON-encoded
    :class:`BackupProgressMessage` (see ``models/backup_job.py``). **This is
    not ``wip_archive.models.ProgressEvent``** — that type is an
    implementation detail and must not be exposed on the wire (Guardrail 2).
    """
    # Permission check on every namespace of the job before we start streaming.
    job = await BackupJob.find_one(BackupJob.job_id == job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Backup job {job_id} not found")
    await _check_job_permission(identity, job, "read")

    return StreamingResponse(
        _sse_stream(job_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",  # disable proxy buffering
        },
    )


# ---------------------------------------------------------------------------
# GET /backup/jobs/{job_id}/download
# ---------------------------------------------------------------------------


@router.get(
    "/jobs/{job_id}/download",
    summary="Download a job's retained archive",
)
async def download_archive(
    job_id: str,
    identity: UserIdentity = Depends(require_api_key),
) -> StreamingResponse:
    """Stream the archive a job retains, wherever it lives.

    Backup jobs serve their output: COMPLETE status required (an incomplete
    backup has no valid archive), and read suffices, on EVERY namespace the
    backup covers: the archive holds each one's data.
    Restore jobs serve their INPUT: it is fully on disk before the job even
    starts, so it is valid regardless of the job's outcome — a FAILED
    restore's input is the most useful one to re-download. It carries the
    archive's own namespaces' data, so admin is required on every namespace
    the job writes and every one the archive holds (_check_job_permission);
    a fresh restore's input, whose sources may not exist here, only to the
    key that created the job or a platform admin.
    """
    job = await BackupJob.find_one(BackupJob.job_id == job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Backup job {job_id} not found")

    if job.kind == BackupJobKind.BACKUP:
        await _check_job_permission(identity, job, "read")
        if job.status != BackupJobStatus.COMPLETE:
            raise HTTPException(
                status_code=409,
                detail=f"Job {job_id} is {job.status}, archive not available",
            )
    else:
        await _check_job_permission(identity, job, "admin", archive_access=True)

    if not job.archive_path:
        raise HTTPException(status_code=500, detail="Job has no archive_path recorded")

    store = get_archive_store()
    if not await _archive_retained(store, job):
        raise HTTPException(
            status_code=410,
            detail=_archive_gone(job),
        )

    size = job.archive_size
    if job.archive_backend != BACKEND_MINIO:
        with contextlib.suppress(OSError):
            size = Path(job.archive_path).stat().st_size

    headers = {
        "Content-Disposition": content_disposition(f"{job.namespace}-{job.job_id}.zip"),
    }
    if size is not None:
        headers["Content-Length"] = str(size)

    return StreamingResponse(
        store.stream_archive(job),
        media_type="application/zip",
        headers=headers,
    )


# ---------------------------------------------------------------------------
# POST /backup/jobs/{job_id}/restore — restore from a retained archive
# ---------------------------------------------------------------------------


async def _insert_restore_from_job(
    store: ArchiveStore,
    src: BackupJob,
    request: RestoreFromJobRequest,
    identity: UserIdentity,
    new_job_id: str,
    object_copied: bool,
    scratch: Path,
) -> BackupJob:
    """Authorize the restore of ``src``'s archive copy and insert its job
    record. Until the record is inserted nothing owns the copy, so any
    failure on the way (a refusal, an insert that meets a database blip)
    discards it: an object copy left behind would stay in the bucket for
    good.

    The redirect and the job's write targets follow the same rules as the
    upload restore: this endpoint writes to the archive's own namespaces
    unless the request redirects them, and a redirect changes what the job
    record must name (the targets it writes, the sources its retained input
    holds)."""
    try:
        prefixes, effective_target = await _authorize_archive_restore(
            scratch, identity
        )
        _check_restore_redirect(
            request.mode, request.target_namespace, prefixes, request.namespace_map
        )
        if request.mode == "merge":
            effective_target = await _authorize_merge_targets(
                identity, prefixes, request.target_namespace, request.namespace_map
            )
        write_targets, job_namespace = _restore_write_targets(
            request.mode, request.namespace_map, request.target_namespace,
            effective_target, prefixes, src.namespace,
        )
        options = {
            "mode": request.mode,
            "target_namespace": _engine_target_namespace(
                request.mode, effective_target, request.namespace_map
            ),
            "namespace_map": request.namespace_map,
            "on_clash": request.on_clash,
            "older_versions": request.older_versions,
            "add_missing": request.add_missing,
            "extend_terminologies": request.extend_terminologies,
            "align_templates": request.align_templates,
            "carry_retirements": request.carry_retirements,
            "skip_documents": request.skip_documents,
            "skip_files": request.skip_files,
            "batch_size": request.batch_size,
            "dry_run": request.dry_run,
            "drop_stale_reporting": request.drop_stale_reporting,
            "drop_unresolved_edges": request.drop_unresolved_edges,
            "allow_failed_verify": request.allow_failed_verify,
            "allow_missing_identity": request.allow_missing_identity,
            "restored_from_job": src.job_id,
        }
        job = BackupJob(
            job_id=new_job_id,
            kind=BackupJobKind.RESTORE,
            namespace=job_namespace,
            # The namespaces this restore writes — the archive's own, unless
            # the request redirected them.
            namespaces=write_targets,
            # The manifest's prefixes, as the upload restore records them
            # (_authorize_archive_restore refuses an archive naming none). The
            # retained input holds these namespaces' data even when the merge
            # writes elsewhere, so download and delete ask about them too.
            source_namespaces=prefixes,
            archive_path=f"{new_job_id}.zip" if object_copied else str(scratch),
            archive_backend=BACKEND_MINIO if object_copied else "local",
            archive_size=scratch.stat().st_size,
            options=options,
            created_by=identity.identity_string if hasattr(identity, "identity_string") else str(identity),
        )
        await backup_service.insert_restore_job(job)
    except Exception as exc:
        await store.discard_materialized(new_job_id, object_copied)
        if isinstance(exc, backup_service.RestoreAlreadyRunningError):
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        raise
    return job


@router.post(
    "/jobs/{job_id}/restore",
    response_model=BackupJobSnapshot,
    status_code=202,
    summary="Restore from an existing job's retained archive",
)
async def restore_from_job(
    job_id: str,
    request: RestoreFromJobRequest,
    http_request: Request,
    identity: UserIdentity = Depends(require_api_key),
) -> BackupJobSnapshot:
    """Re-run a restore (or restore a backup you already made) without
    re-uploading the archive — the bytes are already retained server-side.

    The new restore job receives its OWN archive copy (a server-side object
    copy in the bucket, or a plain scratch copy with its own age), so deleting either job
    never removes the archive out from under the other. Authorization is
    two-layered. Reading the SOURCE job's archive needs admin on every
    namespace whose data that job holds (the ones it writes and, for an
    uploaded restore or merge, the archive's own) — more than a download,
    which needs read: restoring from it writes — and a fresh restore's input
    only to the key that created it or a platform admin. Then the same per-namespace admin checks the upload restore runs,
    over the namespaces the restore will write (the manifest's list, or the
    zip's namespaces/ tree when the manifest lists none).

    One restore or merge runs at a time on an instance: while another one is
    running this answers 409 naming it. A dry run is not held back.

    A merge may be redirected, as on the upload restore: ``target_namespace``
    for a single-namespace archive, ``namespace_map`` to give each namespace of
    a multi-namespace archive its own target. Each destination then needs admin
    too, and the job records the namespaces it writes beside the sources its
    input holds.
    """
    if request.mode not in ("restore", "merge"):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid mode '{request.mode}' — must be 'restore' or 'merge'",
        )
    _validate_merge_options(
        request.mode,
        on_clash=request.on_clash,
        older_versions=request.older_versions,
        add_missing=request.add_missing,
        extend_terminologies=request.extend_terminologies,
        drop_stale_reporting=request.drop_stale_reporting,
        align_templates=request.align_templates,
        carry_retirements=request.carry_retirements,
    )
    _validate_allow_missing_identity(request.mode, request.allow_missing_identity)
    _validate_namespace_map_mode(request.mode, request.namespace_map is not None)

    src = await BackupJob.find_one(BackupJob.job_id == job_id)
    if src is None:
        raise HTTPException(status_code=404, detail=f"Backup job {job_id} not found")

    await _check_job_permission(identity, src, "admin", archive_access=True)

    if src.kind == BackupJobKind.BACKUP and src.status != BackupJobStatus.COMPLETE:
        raise HTTPException(
            status_code=409,
            detail=f"Job {job_id} is {src.status} — no completed archive to restore from",
        )

    store = get_archive_store()
    # Sweep first: a local archive past the retention window goes now, and
    # the check below answers 410 for it. Swept after the check, it vanished
    # between "retained" and the copy, and the caller got a bare 500.
    store.sweep_expired_scratch()
    if not src.archive_path or not await _archive_retained(store, src):
        raise HTTPException(status_code=410, detail=_archive_gone(src))

    new_job_id = f"rst-{uuid.uuid4().hex[:16]}"
    object_copied = src.archive_backend == BACKEND_MINIO
    scratch = await _materialize(store, src, new_job_id, object_copied)

    job = await _insert_restore_from_job(
        store, src, request, identity, new_job_id, object_copied, scratch,
    )

    runner = backup_service.make_direct_restore_runner(
        archive_path=scratch,
        options=job.options,
        job_id=new_job_id,
        requester=_restore_requester(http_request, identity),
    )
    try:
        await backup_service.start_async_job(
            new_job_id, runner, on_event=archive_lifecycle_hook(new_job_id)
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return BackupJobSnapshot.from_job(job)


# ---------------------------------------------------------------------------
# DELETE /backup/jobs/{job_id} — cleanup
# ---------------------------------------------------------------------------


@router.delete(
    "/jobs/{job_id}",
    status_code=204,
    summary="Delete a job (backup, restore, validation or import) and its archive, if any",
)
async def delete_job(
    job_id: str,
    identity: UserIdentity = Depends(require_api_key),
) -> None:
    job = await BackupJob.find_one(BackupJob.job_id == job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Backup job {job_id} not found")

    # Admin on every namespace the job holds data of; a fresh restore's
    # retained input only to its creator or a platform admin.
    await _check_job_permission(identity, job, "admin", archive_access=True)

    if job.status in (BackupJobStatus.PENDING, BackupJobStatus.RUNNING):
        raise HTTPException(
            status_code=409,
            detail=f"Cannot delete a {job.status.value} job; wait for it to finish",
        )

    await get_archive_store().delete_archive(job)

    await job.delete()
