"""CSV/XLSX import API for bulk document creation."""

import asyncio
import csv
import json
import logging
import uuid
import zipfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pymongo.errors import ConnectionFailure

from wip_auth import UserIdentity, check_namespace_permission, require_api_key, resolve_or_404
from wip_auth.registry_client import DependencyUnavailableError
from wip_auth.term_resolution import term_resolution_batch

from ..models.api_models import DocumentCreateRequest
from ..models.backup_job import BackupJob, BackupJobKind, BackupJobSnapshot

# ProgressEvent is taken from backup_service, not from wip_archive: keeping the
# archive library out of the HTTP surface is Guardrail 1 (see api/backup.py).
from ..services.backup_service import AsyncRunner, ProgressEvent, start_async_job
from ..services.document_service import DocumentService
from ..services.errors import dependency_unavailable, error_fields
from ..services.file_storage_client import FileStorageUnavailableError
from ..services.import_service import ImportService
from ..services.nats_client import get_throttle_delay
from ..services.registry_client import RegistryUnreachableError
from ..services.template_store_client import TemplateStoreError, get_template_store_client
from .uploads import read_upload

logger = logging.getLogger(__name__)

try:
    from openpyxl.utils.exceptions import InvalidFileException
except ImportError:  # openpyxl is optional; without it no XLSX is read
    class InvalidFileException(Exception):  # type: ignore[no-redef]
        """Placeholder: never raised when openpyxl is absent."""

# What reading a bad upload raises: the parser's own refusals (ValueError,
# UnicodeDecodeError among them), the csv module's, and a corrupt or
# non-XLSX archive's (a zip that is no workbook raises KeyError from
# openpyxl). Anything else is a fault of ours, not of the file.
_FILE_ERRORS: tuple[type[Exception], ...] = (
    ValueError, csv.Error, zipfile.BadZipFile, InvalidFileException, KeyError,
)

router = APIRouter(prefix="/import", tags=["Import"])


@router.post("/preview")
async def preview_import(
    file: UploadFile = File(..., description="CSV or XLSX file to preview"),
    identity: UserIdentity = Depends(require_api_key),
) -> dict[str, Any]:
    """Preview a CSV/XLSX file: returns headers, sample rows, and detected format.

    Upload a file to see its structure before importing. Use the headers
    to build a column_mapping for the import endpoint.
    """
    content = await read_upload(file)
    if not content:
        raise _unusable("Empty file")

    try:
        return ImportService.preview(content, file.filename or "data.csv")
    except _FILE_ERRORS as e:
        logger.info("Preview refused an unreadable file: %s: %s", type(e).__name__, e)
        raise _parse_failure(e) from None


# The most created rows and failed rows a response lists; counts stay complete.
_MAX_LISTED_RESULTS = 100
_MAX_LISTED_ERRORS = 50


def _unusable(message: str, **extra: Any) -> HTTPException:
    """The answer to an upload that cannot be imported: 422 with the message
    under ``detail.message`` and whatever else the refusal carries beside it,
    never a 200 that a caller would read as an (empty) result."""
    return HTTPException(status_code=422, detail={"message": message, **extra})


def _parse_mapping(column_mapping: str) -> dict[str, Any]:
    """The column mapping; 422 when it is not a JSON object, including one
    nested deeper than the decoder's recursion limit."""
    try:
        mapping = json.loads(column_mapping)
    except json.JSONDecodeError as e:
        raise _unusable(f"Invalid column_mapping JSON: {e}") from None
    except RecursionError:
        raise _unusable("column_mapping is nested too deeply") from None
    if not isinstance(mapping, dict):
        raise _unusable("column_mapping must be a JSON object")
    return mapping


def _parse_failure(e: Exception) -> HTTPException:
    """A file the parser cannot read is the upload's fault: 422. A parser
    refusal (ValueError) keeps its own message; the other _FILE_ERRORS (a
    corrupt XLSX archive, say) read "Failed to parse file". Any other
    exception is not caught here: it is a fault of ours and answers 500."""
    return _unusable(str(e) if isinstance(e, ValueError) else f"Failed to parse file: {e}")


async def _template_for_import(template_id: str) -> dict[str, Any]:
    """The template the import reads its field types from.

    A template-store that cannot answer is an outage (503,
    dependency_unavailable); a template it refuses to serve (e.g. a parent it
    cannot resolve) or does not hold makes the whole file unusable (422, its
    code), one answer for one cause rather than the same error on every row."""
    try:
        template = await get_template_store_client().get_template(template_id=template_id)
    except TemplateStoreError as e:
        if e.unavailable:
            raise dependency_unavailable("template-store", f"template {template_id!r}", e) from e
        raise _unusable(
            f"Template {template_id!r} cannot be used: {e}",
            error_code=e.code or "template_error",
        ) from e
    if template is None:
        # The Registry named this template and the store that holds it has no
        # such record: without its fields every cell would be read as text and
        # every row would fail on the template, so the file is refused here.
        raise _unusable(
            f"Template {template_id!r} not found in the template-store",
            error_code="template_not_found",
        )
    return template


async def _field_types(template_id: str) -> dict[str, str]:
    """Each field's type in the template's latest version, as validation will
    use it: a cell is converted to its field's type before its row is validated.

    A template with no fields gives no types, and its cells are read as text."""
    template = await _template_for_import(template_id)
    return {
        str(f["name"]): str(f["type"])
        for f in template.get("fields") or []
        if isinstance(f, dict) and f.get("name") and f.get("type")
    }


# Rows written between two back-off checks.
_IMPORT_BATCH_SIZE = 50


@dataclass
class _ImportOutcome:
    total: int
    succeeded: int = 0
    failed: int = 0
    skipped: int = 0
    # The written rows by status: a new document, a new version of an
    # existing one, or none (the row matched the current version).
    new: int = 0
    updated: int = 0
    unchanged: int = 0
    created: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    # Set when a row met an outage: the import stopped there, and the run
    # ends as a FAILED job rather than a report of a partly written file.
    outage: dict[str, Any] | None = None


# What a service the import needs not answering raises: the Registry, def-store
# or template-store (DependencyUnavailableError and its Registry subclass, and
# the Registry write client's own), the document store, the object store.
_OUTAGES: tuple[type[BaseException], ...] = (
    DependencyUnavailableError, RegistryUnreachableError, ConnectionFailure,
    FileStorageUnavailableError,
)


def _is_outage(error: dict[str, Any]) -> bool:
    """Whether a row's error entry says a dependency could not be asked,
    rather than anything about the row."""
    return (error.get("error_code") == "dependency_unavailable"
            or (error.get("details") or {}).get("rule") == "registry_unavailable")


async def _import_row(
    doc_service: DocumentService, doc: dict[str, Any], row_num: int, namespace: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Create one row's document: (the created entry, None) or (None, the error entry).

    A cell that could not be converted to its field's type fails the row like
    a validation failure. The error entry carries the row's error_code (and
    details, when there are any), and the row's data, each value cut to 100
    characters, for debugging.
    """
    error: dict[str, Any]
    try:
        created, error = await _create_row(doc_service, doc, row_num, namespace)
        if created is not None:
            return created, None
    except _OUTAGES as e:
        logger.warning("Import row %d met an outage: %s", row_num, e)
        error = _outage_fields(e)
    except Exception as e:
        error = error_fields(e)
    error_info: dict[str, Any] = {"row": row_num, **{k: v for k, v in error.items() if v is not None}}
    if doc.get("data"):
        error_info["data"] = {k: str(v)[:100] for k, v in doc["data"].items()}
    return None, error_info


async def _create_row(
    doc_service: DocumentService, doc: dict[str, Any], row_num: int, namespace: str,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Write one row: (the created entry, {}) or (None, the refusal's error
    fields). A cell that could not be converted is a validation failure."""
    conversion_errors = doc.pop("conversion_errors", None)
    if conversion_errors:
        return None, {"error": "; ".join(conversion_errors), "error_code": "validation_failed"}
    req = DocumentCreateRequest(**doc)
    result, refusal = await doc_service.create_document(req, namespace=namespace)
    if result is not None:
        return {
            "row": row_num,
            "status": _row_status(result.is_new, result.previous_version),
            "document_id": result.document_id,
            "version": result.version,
            "is_new": result.is_new,
        }, {}
    refusal = refusal or {}
    error = {"error": refusal.get("error") or "Validation failed",
             "error_code": refusal.get("error_code") or "validation_failed"}
    if refusal.get("details"):
        error["details"] = refusal["details"]
    return None, error


def _row_status(is_new: bool, previous_version: int | None) -> str:
    """created, updated or unchanged, by the rule the single-document create
    route reports: an existing document with no previous version was not
    written (its data matched the current version)."""
    if is_new:
        return "created"
    return "updated" if previous_version is not None else "unchanged"


def _outage_fields(e: BaseException) -> dict[str, Any]:
    """The error fields of a row that met an outage (_OUTAGES)."""
    if isinstance(e, ConnectionFailure):
        return {"error": str(e), "error_code": "dependency_unavailable",
                "details": {"dependency": "mongodb"}}
    return error_fields(e)


async def _import_rows(
    documents: list[dict[str, Any]], namespace: str, skip_errors: bool,
    on_batch: Callable[[_ImportOutcome], Awaitable[None]] | None = None,
) -> _ImportOutcome:
    """Create every row's document in order, each through the single-item
    create path (its own Registry call and write), so a failing row is
    reported by its row number.

    Without skip_errors the first failing row stops the import and the rows
    after it are counted as skipped. A row that met an outage (a service the
    write needs could not be asked) stops it whatever skip_errors says: every
    later row would meet the same outage, so they are counted as skipped and
    the outage is recorded for the caller to report.

    ``on_batch``, when given, is awaited after every batch of rows with the
    outcome so far — the job runner uses it to publish progress.
    """
    doc_service = DocumentService()
    outcome = _ImportOutcome(total=len(documents))

    # One write batch for the whole file: rows repeating a term value
    # resolve it once (see wip_auth.term_resolution).
    with term_resolution_batch():
        for batch_start in range(0, outcome.total, _IMPORT_BATCH_SIZE):
            batch = documents[batch_start:batch_start + _IMPORT_BATCH_SIZE]
            for i, doc in enumerate(batch):
                row_num = batch_start + i + 2  # +2 for 1-indexed + header row
                created, error = await _import_row(doc_service, doc, row_num, namespace)
                if created is not None:
                    outcome.succeeded += 1
                    outcome.created.append(created)
                    _count_status(outcome, created["status"])
                    continue
                outcome.failed += 1
                outcome.errors.append(error or {})
                if error and _is_outage(error):
                    outcome.outage = error
                if outcome.outage is not None or not skip_errors:
                    outcome.skipped = outcome.total - (outcome.succeeded + outcome.failed)
                    return outcome
            if on_batch is not None:
                await on_batch(outcome)
            # Write endpoints back off while the reporting consumer lags
            # (nats_client.get_throttle_delay); an import is the largest of them.
            await asyncio.sleep(get_throttle_delay())
    return outcome


def _count_status(outcome: _ImportOutcome, status: str) -> None:
    if status == "created":
        outcome.new += 1
    elif status == "updated":
        outcome.updated += 1
    else:
        outcome.unchanged += 1


def _import_response(outcome: _ImportOutcome) -> dict[str, Any]:
    """The import's report: complete counts, the listed rows cut to their caps."""
    return {
        "total_rows": outcome.total,
        "succeeded": outcome.succeeded,
        "created": outcome.new,
        "updated": outcome.updated,
        "unchanged": outcome.unchanged,
        "failed": outcome.failed,
        "skipped": outcome.skipped,
        "results": outcome.created[:_MAX_LISTED_RESULTS],
        "results_truncated": len(outcome.created) > _MAX_LISTED_RESULTS,
        "errors": outcome.errors[:_MAX_LISTED_ERRORS],
        "errors_truncated": len(outcome.errors) > _MAX_LISTED_ERRORS,
    }


def _import_result(outcome: _ImportOutcome) -> dict[str, Any]:
    """The report as it stands on the job record: the import's answer, under
    the discriminator the ``result`` field shares with a validation's findings
    and a restore dry run's plan."""
    return {"result_kind": "import_report", **_import_response(outcome)}


class ImportStoppedError(Exception):
    """An import run stopped at a row that met an outage — the Registry,
    def-store, template-store or the store did not answer — so the rows after
    it were never attempted.

    Its ``details`` are the report of what was written, which rides the job's
    terminal error event onto the record (the way a refused merge keeps its
    account): the caller that started the import needs the two together — that
    it failed, and how far it got.
    """

    def __init__(self, message: str, report: dict[str, Any]) -> None:
        super().__init__(message)
        self.details = report


def _progress_fields(outcome: _ImportOutcome) -> tuple[str, float, int]:
    """The progress event's message, percent and rows-done for an outcome so
    far. The run stays below 100 until it emits its terminal event."""
    done = outcome.succeeded + outcome.failed + outcome.skipped
    percent = round(done / outcome.total * 95, 1) if outcome.total else 95.0
    return (
        f"processed {outcome.succeeded + outcome.failed}/{outcome.total} "
        f"row(s): {outcome.new} created, {outcome.updated} updated, "
        f"{outcome.unchanged} unchanged, {outcome.failed} failed",
        min(percent, 95.0),
        done,
    )


async def _record_import_progress(
    job_id: str, outcome: _ImportOutcome,
    progress_callback: Callable[[ProgressEvent], None],
) -> None:
    """Publish where a running import has got: an event for the SSE stream,
    and the counts on the record.

    The record is the part that outlives the process. An import holds its
    parsed rows in memory, so a run the process lost cannot resume — the
    counts it persisted are the only account of which rows were written.
    A record write that fails is not worth stopping the import over: the
    terminal event carries the full report either way.
    """
    message, percent, done = _progress_fields(outcome)
    progress_callback(ProgressEvent(
        phase="phase_import",
        message=message,
        percent=percent,
        current=done,
        total=outcome.total,
    ))
    try:
        job = await BackupJob.find_one(BackupJob.job_id == job_id)
        if job is not None:
            await job.set({BackupJob.result: _import_result(outcome)})
    except Exception:
        logger.warning("Could not persist import progress for job %s", job_id)


def make_import_runner(
    job_id: str, documents: list[dict[str, Any]], namespace: str, skip_errors: bool,
) -> AsyncRunner:
    """Build the runner that writes an uploaded file's rows.

    The file is parsed and its rows built before the route answers, so a file
    the caller cannot read is refused there with 422 and never becomes a job.
    What runs here is the writing — at one Registry call and one write per row,
    which is the part that takes minutes and would otherwise hold the request
    open for all of them.
    """

    async def runner(progress_callback: Callable[[ProgressEvent], None]) -> Any:
        progress_callback(ProgressEvent(
            phase="start",
            message=f"Importing {len(documents)} row(s) into namespace '{namespace}'",
            percent=0,
        ))

        async def on_batch(outcome: _ImportOutcome) -> None:
            await _record_import_progress(job_id, outcome, progress_callback)

        outcome = await _import_rows(documents, namespace, skip_errors, on_batch=on_batch)
        if outcome.outage is not None:
            raise ImportStoppedError(
                f"The import stopped at row {outcome.outage['row']}: "
                f"{outcome.outage['error']}; the rows after it were not attempted",
                _import_result(outcome),
            )
        progress_callback(ProgressEvent(
            phase="complete",
            message=(
                f"Import complete: {outcome.total} row(s): {outcome.new} created, "
                f"{outcome.updated} updated, {outcome.unchanged} unchanged, "
                f"{outcome.failed} failed, {outcome.skipped} skipped"
            ),
            percent=100,
            details=_import_result(outcome),
        ))

    return runner


# The import side of the CSV formula escape (wip_auth.csv_cells).
_UNESCAPE_NOTE = (
    "In a CSV file (not XLSX), a text cell that starts with an apostrophe "
    "followed by =, +, -, @, tab, carriage return or another apostrophe loses "
    "that one apostrophe: it is the "
    "escape WIP's CSV exports write so a spreadsheet does not run the cell as a "
    "formula. To import such a value literally, double the apostrophe."
)


async def _start_import_job(
    identity: UserIdentity, namespace: str, template_id: str, filename: str,
    column_mapping: dict[str, Any], skip_errors: bool, documents: list[dict[str, Any]],
) -> BackupJob:
    """Record the upload as an import job and start its run.

    The options are what the caller sent, resolved: the canonical template id
    rather than the spelling in the form, so the record says what was written
    against and the import can be read back, or replayed, from the job alone.
    """
    job_id = f"imp-{uuid.uuid4().hex[:16]}"
    job = BackupJob(
        job_id=job_id,
        kind=BackupJobKind.IMPORT,
        namespace=namespace,
        namespaces=[namespace],
        options={
            "filename": filename,
            "template_id": template_id,
            "column_mapping": column_mapping,
            "skip_errors": skip_errors,
            "total_rows": len(documents),
        },
        created_by=(
            identity.identity_string
            if hasattr(identity, "identity_string") else str(identity)
        ),
    )
    await job.insert()

    try:
        await start_async_job(job_id, make_import_runner(job_id, documents, namespace, skip_errors))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return job


@router.post("", response_model=BackupJobSnapshot, status_code=202)
async def import_documents(
    file: UploadFile = File(..., description=f"CSV or XLSX file to import. {_UNESCAPE_NOTE}"),
    template_id: str = Form(..., description="Template ID for the documents"),
    column_mapping: str = Form(..., description="JSON object mapping CSV columns to template fields, e.g. {\"Name\": \"name\", \"Email\": \"email\"}"),
    namespace: str = Form(..., description="Target namespace"),
    skip_errors: bool = Form(
        True,
        description="Report a row that fails and go on with the next (the default); "
                    "false stops at the first failing row and reports the rest skipped",
    ),
    identity: UserIdentity = Depends(require_api_key),
) -> BackupJobSnapshot:
    """Import documents from a CSV/XLSX file, as a job.

    Upload a file with a column mapping to create documents in bulk.
    Use the /preview endpoint first to see the file structure.

    The column_mapping maps CSV column names to template field names:
    {"CSV Column Name": "template_field_name", ...}

    Term fields: use human-readable values in the file (e.g., "United Kingdom").
    WIP resolves them to term_ids automatically.

    Cells are converted to their field's type before validation: number fields
    take numerals written with ASCII digits (`-2.5`, `1e3`), integer fields
    ASCII digits with an optional sign (`-42`) — a text cell with a decimal
    point or an exponent fails an integer field's row, while an XLSX cell
    holding a whole number (`30.0`) reads as one. Boolean fields true/false,
    yes/no or 1/0 (any case), date fields YYYY-MM-DD (an XLSX date cell works
    as is), datetime fields ISO 8601. A cell that cannot be read as its field's
    type fails its row, reported in ``errors`` like a validation failure.

    The answer is 202 and the job: the rows are written in the background,
    one create per row, which for a large file is minutes of work no caller
    should hold a request open for. Poll
    ``GET /api/document-store/backup/jobs/{job_id}`` (or its SSE stream at
    ``.../events``) for progress; the counts refresh on the record every 50
    rows. ``result`` then holds the report: every row is attempted and
    reported (``skip_errors`` true, the default) unless ``skip_errors`` is
    false. Leaving and coming back is safe — leaving never stopped the import,
    and the job record says what it did.

    A file that cannot be read, a mapping naming columns the file has not got,
    a template that cannot be used and an oversized upload are refused here,
    with 422 (or 413), before the job exists: nothing is written and there is
    no job to poll.

    Rows that fail validation do not fail the job — the import ran, and its
    report is the deliverable. A row that meets an outage (the Registry,
    def-store, template-store or the store not answering) does: the job is
    FAILED, its ``error`` names the row it stopped at and its ``result`` the
    report so far, with the rows after it counted as skipped.

    Each entry of ``errors`` carries the row's error_code. ``results`` lists at most the first 100
    created rows and ``errors`` the first 50 failed ones; ``results_truncated``
    and ``errors_truncated`` say when a list was cut, and ``succeeded`` /
    ``failed`` always count every row.
    """
    await check_namespace_permission(identity, namespace, "write")

    # Resolve template_id synonym. bypass_cache: write door — the import
    # creates documents against whatever template the Registry names now.
    # readable: every document would reference the template, so one the
    # inbound gate refuses answers as one that names nothing, before a job
    # starts that would only fail each row on it.
    template_id = await resolve_or_404(
        template_id, "template", namespace, param_name="template_id",
        bypass_cache=True, readable=True,
    )

    content = await read_upload(file)
    if not content:
        raise _unusable("Empty file")

    mapping = _parse_mapping(column_mapping)

    try:
        headers, rows = ImportService.parse_rows(content, file.filename or "data.csv")
    except _FILE_ERRORS as e:
        logger.info("Import refused an unreadable file: %s: %s", type(e).__name__, e)
        raise _parse_failure(e) from None

    # Validate mapping references valid columns
    invalid_cols = [col for col in mapping if col not in headers]
    if invalid_cols:
        raise _unusable(
            f"Column mapping references columns not found in file: {invalid_cols}",
            available_columns=headers,
        )

    documents = ImportService.build_documents(
        rows, template_id, mapping, namespace,
        field_types=await _field_types(template_id),
    )
    if not documents:
        raise _unusable("No documents to import (file may be empty)")

    # Everything the caller could get wrong is settled; what is left is the
    # writing, so this is where the job starts and the request ends.
    job = await _start_import_job(
        identity, namespace, template_id, file.filename or "data.csv",
        mapping, skip_errors, documents,
    )
    return BackupJobSnapshot.from_job(job)
