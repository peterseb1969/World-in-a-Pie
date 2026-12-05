"""BackupJob model for the Document Store service.

Tracks long-running backup, restore, validation and CSV-import jobs, run
in-process by document-store's own engines. Created when a caller POSTs to
/api/document-store/backup/namespaces/{ns}/backup, .../restore or
.../validate, or to /api/document-store/backup/jobs/{id}/restore, or to
/api/document-store/import, and by a restore that wrote data, which starts a
validation job per namespace it wrote;
updated as the engine emits progress events; read by the SSE and status
endpoints.

The MongoDB-persisted record is the durable source of truth for progress so a
service restart or a second uvicorn worker can still report a sensible last-known
state. The in-process asyncio.Queue used by SSE is a latency optimization that
sits on top of this record.
"""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, ClassVar

from beanie import Document as BeanieDocument
from pydantic import BaseModel, Field
from pymongo import DESCENDING, IndexModel

from .api_models import StrictModel


class BackupJobKind(StrEnum):
    """What long-running operation this job is running."""

    BACKUP = "backup"
    RESTORE = "restore"
    # Verifies a namespace's referential, identity and mandatory-field
    # integrity. Shares this record because it shares the machinery — progress
    # events, SSE, persisted status, the warnings list — and a restore links to
    # the validation it triggered, so the two belong in one place.
    VALIDATE = "validate"
    # Creates documents from CSV/XLSX rows. A file of tens of thousands of
    # rows runs for minutes at the one-Registry-call-per-row rate, so the
    # route cannot answer with the report and stay reachable: it hands back
    # this record instead. Same machinery as VALIDATE — progress events, SSE,
    # persisted status — plus the row report, which rides `result` the way a
    # validation's findings do.
    IMPORT = "import"


class BackupJobStatus(StrEnum):
    """Lifecycle status for a backup/restore job."""

    PENDING = "pending"      # Created, run not yet started
    RUNNING = "running"      # Run in progress
    COMPLETE = "complete"    # Finished successfully
    FAILED = "failed"        # Aborted with an error


# The index that lets one restore write at a time (BackupJob.running_restore).
RUNNING_RESTORE_INDEX = "backup_one_running_restore_idx"


class BackupJob(BeanieDocument):
    """
    A long-running backup, restore, validation or CSV-import job.

    Jobs are created immediately on request; the run is an asyncio task on
    the service's event loop. Its progress events are persisted here as they
    arrive; the SSE endpoint can replay the latest known state to
    reconnecting clients from this document.

    Not a namespaced entity: a job can span namespaces (a multi-namespace
    backup or restore), and the job_id is globally unique.
    """

    # Identity
    job_id: str = Field(
        ...,
        description="Globally unique job ID: 'bkp-' (backup), 'rst-' (restore), 'val-' (validation) or 'imp-' (CSV/XLSX import) prefix + 16 hex chars (UUID4-derived)"
    )
    kind: BackupJobKind = Field(
        ...,
        description="backup (namespace export), restore (archive import), validate (integrity check) or import (documents from CSV/XLSX rows)"
    )
    namespace: str = Field(
        ...,
        description="Primary namespace (the URL anchor). It need not be the "
                    "first of `namespaces`, nor one of them; for a "
                    "single-namespace restore it is the target, but a "
                    "multi-namespace restore writes several — each archived "
                    "namespace into itself, or into its `namespace_map` "
                    "target when a merge or fresh restore carries one — so "
                    "use `namespaces` for the actual restored set."
    )
    namespaces: list[str] = Field(
        default_factory=list,
        description="All namespaces this job spans. For a backup: the exported "
                    "set (1 for a single-namespace backup). For a restore: the "
                    "namespaces it writes into — for restore and merge the "
                    "archive's own, read from its manifest (the scalar "
                    "namespace when the manifest was unreadable), for a fresh "
                    "restore the namespace map's targets, for a redirected "
                    "merge its target_namespace. For a validation: the "
                    "namespace validated.",
    )
    source_namespaces: list[str] = Field(
        default_factory=list,
        description="For an uploaded restore in restore or merge mode: the "
                    "archive's own namespaces, whose data its retained input "
                    "carries. A redirected merge writes to a target other than "
                    "these, so `namespaces` alone does not name them. Empty "
                    "for backups and fresh restores.",
    )

    # Lifecycle
    status: BackupJobStatus = Field(
        default=BackupJobStatus.PENDING,
        description="Current lifecycle status"
    )
    phase: str | None = Field(
        default=None,
        description="Current phase from the latest progress event (e.g. 'phase_documents')"
    )
    percent: float | None = Field(
        default=None,
        ge=0.0,
        le=100.0,
        description="Progress percentage (0-100) from the latest event"
    )
    message: str | None = Field(
        default=None,
        description="Human-readable message from the latest event"
    )
    error: str | None = Field(
        default=None,
        description="Error message if status is 'failed'"
    )

    # Timestamps
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="When the job was created"
    )
    started_at: datetime | None = Field(
        default=None,
        description="When the run started"
    )
    completed_at: datetime | None = Field(
        default=None,
        description="When the job reached a terminal status (complete or failed)"
    )

    # Archive tracking
    archive_path: str | None = Field(
        default=None,
        description="Archive locator: a local filesystem path when "
                    "archive_backend is 'local', an object key in the "
                    "backup bucket when it is 'minio' (the historical "
                    "name for the S3 object-store backend; Garage serves it)"
    )
    archive_backend: str = Field(
        default="local",
        description="Where the archive lives: 'local' (scratch filesystem, "
                    "no durability promise) or 'minio' (dedicated object-store bucket; the value is the backend's historical name — Garage serves it)."
    )
    archive_size: int | None = Field(
        default=None,
        ge=0,
        description="Archive size in bytes. A backup records it once its "
                    "archive is on disk or in the bucket; a restore records "
                    "it when the job is created, from the archive it writes "
                    "from."
    )

    # Caller-supplied options (request body) for reproducibility and audit
    options: dict[str, Any] = Field(
        default_factory=dict,
        description="The request body / options that initiated the job"
    )

    # A validation job's findings: status, summary counts, and a capped
    # sample of issues. Capped deliberately — a namespace with a systematic
    # problem produces one issue per document, and the job record is not the
    # right place to hold a quarter of a million of them.
    # An import job's report is written the same way, and rewritten with the
    # counts so far as its rows are written: a run the process lost mid-way
    # then still says how far it got.
    result: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Structured outcome for jobs that produce one: a validation's "
            "findings, a restore dry run's plan, a backup's omissions "
            "(how many inactive template versions it left out, per namespace), "
            "an import's row report (result_kind: import_report, and while it "
            "runs the counts so far), or a refused merge's every "
            "incompatibility (result_kind: merge_refused, with the "
            "template_alignment account when settling align_templates "
            "refused it)"
        )
    )

    # Validation jobs a completed restore kicked off, one per restored
    # namespace. The restore does not wait for them: its own data is committed
    # either way, and blocking on verification would make a fast restore slow.
    validation_job_ids: list[str] = Field(
        default_factory=list,
        description="Validation jobs triggered by this restore"
    )

    # Non-fatal findings surfaced during the job (e.g. a reporting verdict of
    # `failed` or `unverified` after the verification wait). A completed job
    # with warnings succeeded — the warnings say what to double-check.
    warnings: list[str] = Field(
        default_factory=list,
        description="Non-fatal warnings accumulated while the job ran"
    )

    # Provenance
    created_by: str = Field(
        ...,
        description="identity_string of the caller who created the job"
    )

    # One restore writes at a time on an instance: two restores running at
    # once can both find a file key free and then both write it. True from
    # the insert of a restore that writes (not a dry run) until the job is
    # terminal; the partial unique index below lets only one record carry
    # it, so the insert of a second one is refused atomically.
    running_restore: bool | None = Field(
        default=None,
        description="Set while this restore writes; at most one job carries it",
    )

    class Settings:
        name = "backup_jobs"
        indexes: ClassVar[list[IndexModel]] = [
            # Unique job lookup
            IndexModel([("job_id", 1)], unique=True, name="backup_job_id_unique_idx"),
            # Namespace + status filter (for dashboards / list endpoints)
            IndexModel([("namespace", 1), ("status", 1)], name="backup_ns_status_idx"),
            # The list endpoint's namespace filter also matches every
            # namespace a job spans and every archive source it carries.
            IndexModel([("namespaces", 1)], name="backup_namespaces_idx"),
            IndexModel([("source_namespaces", 1)], name="backup_source_namespaces_idx"),
            # Cleanup cron scans by created_at
            IndexModel([("created_at", DESCENDING)], name="backup_created_at_idx"),
            # Audit: who created it
            IndexModel([("created_by", 1)], name="backup_created_by_idx", sparse=True),
            IndexModel(
                [("running_restore", 1)], unique=True, name=RUNNING_RESTORE_INDEX,
                partialFilterExpression={"running_restore": True},
            ),
        ]


class BackupProgressMessage(BaseModel):
    """SSE wire envelope for backup/restore progress events.

    **Guardrail 2 (CASE-23 Phase 3)** — this type is the public contract for
    the SSE endpoint. It is deliberately **not** ``wip_archive.models.ProgressEvent``:
    the archive library's event type is an implementation detail that must
    not leak to clients, so a rewrite of the engines can still emit the same
    wire format without breaking clients or the @wip/client TypeScript types.

    The fields below are the stable subset of information that SSE
    subscribers need. ``phase`` is intentionally a free-form string (Guardrail 3).
    """

    job_id: str = Field(..., description="The BackupJob.job_id this event belongs to")
    status: BackupJobStatus = Field(..., description="Current lifecycle status of the job")
    phase: str | None = Field(
        default=None,
        description=(
            "Current phase name — a free-form runtime convention shared "
            "between producer and consumer, not a schema contract. Phase "
            "names may change in a future implementation."
        ),
    )
    percent: float | None = Field(
        default=None,
        ge=0.0,
        le=100.0,
        description="Progress percentage (0-100), if known",
    )
    message: str | None = Field(default=None, description="Human-readable status message")
    current: int | None = Field(
        default=None,
        ge=0,
        description="Items processed so far in the current phase (if applicable)",
    )
    total: int | None = Field(
        default=None,
        ge=0,
        description="Total items to process in the current phase (if applicable)",
    )
    details: dict[str, Any] | None = Field(
        default=None,
        description="Opaque per-phase details (counts, sizes, skipped entities)",
    )


class BackupRequest(StrictModel):
    """Request body for POST /backup/namespaces/{namespace}/backup.

    Most fields map to keyword arguments of the underlying backup engine; the
    factory in ``backup_service`` forwards this dict as ``options``. The
    multi-namespace selectors (`namespaces`, `all_namespaces`) are resolved in
    the endpoint, not forwarded to the engine.
    """

    namespaces: list[str] | None = Field(
        default=None,
        description=(
            "Also back up these namespaces into the same archive "
            "(joined with the URL's {namespace}). Omit for single-namespace."
        ),
    )
    all_namespaces: bool = Field(
        False,
        description=(
            "Back up EVERY namespace the registry lists (incl. 'wip') "
            "into one archive. Overrides `namespaces`/{namespace}."
        ),
    )
    include_files: bool = Field(
        False, description="Include file blobs in the archive"
    )
    include_inactive: bool = Field(
        False,
        description="Retired parameter — rejected with 400 if set. Its filter "
                    "matched a status no persisted entity carries, so it never "
                    "excluded anything. Backups carry every entity in every "
                    "status; the one exception is inactive template versions "
                    "nothing in the archive needs (see "
                    "include_inactive_templates).",
    )
    include_inactive_templates: bool = Field(
        False,
        description=(
            "Keep every inactive template version. By default a backup leaves "
            "out the inactive versions nothing in the archive needs: it carries "
            "every version that is not inactive (drafts included), every "
            "inactive version an exported document is pinned to or a carried "
            "version extends or pins as a nested template, and the highest "
            "version of a template whose versions are all inactive. A document "
            "or nested pin that names no version (a row stored before pins "
            "were required) keeps every version of its template."
        ),
    )
    skip_documents: bool = Field(
        False,
        description=(
            "Skip documents: the archive carries neither their rows nor their "
            "Registry entries (an entry restored with no document behind it "
            "would claim the document's identity keys), and its manifest "
            "records include_all_versions false."
        ),
    )
    skip_closure: bool = Field(
        False,
        description="Retired toolkit-export parameter — rejected with 400 if "
                    "set. The direct engine always includes term relations.",
    )
    skip_synonyms: bool = Field(
        False,
        description="Retired toolkit-export parameter — rejected with 400 if "
                    "set. Synonyms travel inside registry entries.",
    )
    latest_only: bool = Field(
        False,
        description="Retired toolkit-export parameter — rejected with 400 if "
                    "set. The direct engine exports every version; when this "
                    "flag was silently ignored it also mis-stamped the "
                    "manifest as latest-only.",
    )
    template_prefixes: list[str] | None = Field(
        default=None,
        description="Retired toolkit-export parameter — rejected with 400 if "
                    "set. The direct engine has no template filter.",
    )
    dry_run: bool = Field(
        False,
        description="Retired toolkit-export parameter — rejected with 400 if "
                    "set. (Restore, by contrast, supports a real dry run.)",
    )


# NOTE: restore's multipart form fields are bound directly as Form(...)
# parameters on `start_restore` (api/backup.py) — deliberately no request
# model here. A previous `RestoreRequest` model existed but was never wired
# to the route, so its declared bounds were unenforced prose (CASE-564); the
# one meaningful bound (batch_size 1..500) lives on the Form declaration.


class RestoreFromJobRequest(StrictModel):
    """Request body for POST /backup/jobs/{job_id}/restore.

    Unlike the upload restore (multipart form), this endpoint takes JSON —
    the archive is already retained server-side, so there is no file part.
    This model IS wired to the route, so its bounds are enforced.
    """

    mode: str = Field(
        "restore",
        description=(
            "'restore' requires an empty target and inserts everything; "
            "'merge' takes the archive as a delta against an existing, "
            "possibly non-empty namespace."
        ),
    )
    target_namespace: str | None = Field(
        None,
        description=(
            "Where to write. Honoured or refused, never ignored: 'restore' "
            "writes each archived namespace to itself and refuses a different "
            "target; a 'merge' of a single-namespace archive writes into this "
            "namespace. A multi-namespace archive takes no target here — "
            "redirect its namespaces with namespace_map."
        ),
    )
    namespace_map: dict[str, str] | None = Field(
        None,
        description=(
            "Merge only — explicit {source: target} for EVERY namespace the "
            "archive carries, e.g. {\"kb\": \"kb2\", \"library\": "
            "\"library2\"}. Each target must exist and the caller must be "
            "admin on it; ids are preserved, so the archive's ids must be "
            "free on this install, and every namespace and reference arriving "
            "with them is rewritten to carry the target's name. One "
            "destination per source. Pass this or target_namespace, not both."
        ),
    )
    on_clash: str = Field(
        "skip",
        description=(
            "Merge only — what to do when the target already holds a "
            "document's identity. 'skip' keeps the target's; 'overwrite' "
            "appends the archive's latest version on top of it; 'newer' does "
            "so only when the archive's copy was updated more recently."
        ),
    )
    older_versions: str = Field(
        "retire",
        description=(
            "Merge only — when 'overwrite' or 'newer' appends the archive's "
            "version on top of the target's, what happens to the target's "
            "older versions. 'retire' (default) soft-deletes them, as a normal "
            "write does; 'keep' leaves them active, so the document has "
            "several active versions."
        ),
    )
    add_missing: bool = Field(
        False,
        description=(
            "Merge only — insert terminologies and templates the target does "
            "not have, instead of refusing."
        ),
    )
    extend_terminologies: bool = Field(
        False,
        description=(
            "Merge only — add terms the target's terminology is missing, "
            "and give the target's copy of an active term the names only the "
            "archive's copy has; a target term that is not active (deprecated "
            "or inactive) gains none, and a term the archive retired gives "
            "none."
        ),
    )
    align_templates: bool = Field(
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
    )
    carry_retirements: bool = Field(
        False,
        description=(
            "Merge only — retire the target's active terms that the archive "
            "has retired, with the archive's reason and replacement. Without "
            "it they stay active and are reported as kept."
        ),
    )
    skip_documents: bool = Field(
        False,
        description="Skip documents: neither their rows nor their Registry entries are restored",
    )
    skip_files: bool = Field(
        False,
        description="Skip files: neither their records, their blobs nor their Registry entries are restored",
    )
    batch_size: int = Field(
        500, ge=1, le=500, description="Document write batch size"
    )
    dry_run: bool = Field(
        False,
        description=(
            "Run the preconditions and report what would happen without "
            "writing anything."
        ),
    )
    drop_stale_reporting: bool = Field(
        False,
        description=(
            "mode='restore' only. When the target namespace's reporting "
            "schema already holds tables (stale data that would shadow the "
            "restore), drop it before restoring. Without this flag such a "
            "restore refuses."
        ),
    )
    drop_unresolved_edges: bool = Field(
        False,
        description=(
            "Drop edge documents (templates with usage 'relationship') whose source_ref or target_ref points at a document that is neither in the archive nor on this install. They are not restored, with all their versions, and the job result and the restore provenance list each one. Without it they are restored with the archived id. Plain reference fields always keep their value; references that do not resolve are listed either way. A merge refuses unresolved references, so for a merge this is what lets such edges be left out."
        ),
    )
    allow_failed_verify: bool = Field(
        False,
        description=(
            "Restore an archive whose own verification failed. When the newest "
            "step of the archive's derived_from chain records verdict 'fail', "
            "the restore (dry runs included) refuses unless this is set; then "
            "it proceeds with a warning and the restore provenance records "
            "accepted_failed_verify."
        ),
    )
    allow_missing_identity: bool = Field(
        False,
        description=(
            "Restore only — proceed even when the archive carries entity rows "
            "but no registry identity rows (e.g. a CLI export made with "
            "--skip-synonyms). Without it such a restore refuses, because the "
            "restored namespace would fail every id-based read while looking "
            "healthy on list surfaces. Rejected for a merge."
        ),
    )


# The snapshot serves the stored model's own field texts rather than copies:
# the descriptions live on BackupJob and the snapshot reads them from there,
# so the served spec cannot drift from what the job record says.
_JOB_FIELD_DESCRIPTIONS = {
    name: field.description for name, field in BackupJob.model_fields.items()
}


class BackupJobSnapshot(BaseModel):
    """API response shape for a BackupJob — hides mongo _id and trims internals.

    Every field carries the stored model's own description, so the served
    spec says what a job field means without restating it.
    """

    job_id: str = Field(description=_JOB_FIELD_DESCRIPTIONS["job_id"])
    kind: BackupJobKind = Field(description=_JOB_FIELD_DESCRIPTIONS["kind"])
    namespace: str = Field(description=_JOB_FIELD_DESCRIPTIONS["namespace"])
    namespaces: list[str] = Field(
        default_factory=list,
        description=_JOB_FIELD_DESCRIPTIONS["namespaces"],
    )
    source_namespaces: list[str] = Field(
        default_factory=list,
        description=_JOB_FIELD_DESCRIPTIONS["source_namespaces"],
    )
    status: BackupJobStatus = Field(description=_JOB_FIELD_DESCRIPTIONS["status"])
    phase: str | None = Field(
        default=None, description=_JOB_FIELD_DESCRIPTIONS["phase"]
    )
    percent: float | None = Field(
        default=None, description=_JOB_FIELD_DESCRIPTIONS["percent"]
    )
    message: str | None = Field(
        default=None, description=_JOB_FIELD_DESCRIPTIONS["message"]
    )
    error: str | None = Field(
        default=None, description=_JOB_FIELD_DESCRIPTIONS["error"]
    )
    created_at: datetime = Field(description=_JOB_FIELD_DESCRIPTIONS["created_at"])
    started_at: datetime | None = Field(
        default=None, description=_JOB_FIELD_DESCRIPTIONS["started_at"]
    )
    completed_at: datetime | None = Field(
        default=None, description=_JOB_FIELD_DESCRIPTIONS["completed_at"]
    )
    archive_size: int | None = Field(
        default=None, description=_JOB_FIELD_DESCRIPTIONS["archive_size"]
    )
    archive_backend: str = Field(
        default="local", description=_JOB_FIELD_DESCRIPTIONS["archive_backend"]
    )
    options: dict[str, Any] = Field(
        default_factory=dict, description=_JOB_FIELD_DESCRIPTIONS["options"]
    )
    warnings: list[str] = Field(
        default_factory=list, description=_JOB_FIELD_DESCRIPTIONS["warnings"]
    )
    result: dict[str, Any] | None = Field(
        default=None, description=_JOB_FIELD_DESCRIPTIONS["result"]
    )
    validation_job_ids: list[str] = Field(
        default_factory=list, description=_JOB_FIELD_DESCRIPTIONS["validation_job_ids"]
    )
    created_by: str = Field(description=_JOB_FIELD_DESCRIPTIONS["created_by"])

    @classmethod
    def from_job(cls, job: BackupJob) -> "BackupJobSnapshot":
        """Build a snapshot from a BackupJob document."""
        return cls(
            job_id=job.job_id,
            kind=job.kind,
            namespace=job.namespace,
            namespaces=job.namespaces,
            source_namespaces=job.source_namespaces,
            status=job.status,
            phase=job.phase,
            percent=job.percent,
            message=job.message,
            error=job.error,
            created_at=job.created_at,
            started_at=job.started_at,
            completed_at=job.completed_at,
            archive_size=job.archive_size,
            archive_backend=job.archive_backend,
            options=job.options,
            warnings=job.warnings,
            result=job.result,
            validation_job_ids=job.validation_job_ids,
            created_by=job.created_by,
        )
