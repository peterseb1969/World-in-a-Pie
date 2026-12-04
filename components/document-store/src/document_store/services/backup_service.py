"""Backup/restore job orchestration.

One execution path: ``start_async_job`` + ``AsyncRunner``. The async
DirectBackupEngine / DirectRestoreEngine run as coroutines directly on the
event loop, feeding a queue→consumer→persist→SSE pipeline. (A second,
thread-based path for the retired sync-toolkit runners was removed once its
last producers went away.)

Design notes
------------
* **Per-job state is process-local.** The ``_job_queues`` dict lives in this
  module and only the worker that started the job can stream live events
  from its queue. The durable state is the ``BackupJob`` record in MongoDB,
  so status endpoints in *any* worker still work via polling.
* **The runner is a parameter**, not a hardcoded import, so tests can pass a
  fake runner that emits scripted events instead of running a real engine.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import httpx as _httpx
from beanie.odm.operators.update.array import Push
from pymongo.errors import DuplicateKeyError
from wip_archive.exceptions import ArchiveError  # noqa: F401  (re-exported for api/backup.py)
from wip_archive.models import ProgressEvent

from wip_auth import service_api_key

from ..models.backup_job import (
    RUNNING_RESTORE_INDEX,
    BackupJob,
    BackupJobKind,
    BackupJobStatus,
)
from .reporting_client import REPORTING_SYNC_KEY

if TYPE_CHECKING:
    from .backup_engine import RestoreRequester

logger = logging.getLogger("document_store.backup_service")

# Detached background tasks (fire-and-forget). Holding a strong reference
# keeps them alive against asyncio's weak-reference task tracking, which
# would otherwise GC them mid-flight. Tasks self-discard on completion.
# RUF006.
_bg_tasks: set[asyncio.Task[Any]] = set()


def _track(task: asyncio.Task[Any]) -> asyncio.Task[Any]:
    """Pin a detached task against GC; auto-discard on completion."""
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return task


async def _trigger_reporting_batch_sync(namespace: str) -> bool:
    """POST to reporting-sync's batch endpoint; True when it accepted the
    request (a 2xx).

    Called after a successful restore so that the restored documents appear
    in PostgreSQL. Failures are logged but never propagated — reporting-sync
    is a convenience layer, not a correctness dependency.
    """
    url = os.getenv("REPORTING_SYNC_URL", "http://wip-reporting-sync:8005")
    try:
        api_key = service_api_key(*REPORTING_SYNC_KEY)
        async with _httpx.AsyncClient(timeout=10) as client:
            # Query parameter, not JSON body — the route reads the query
            # string; a body is silently ignored and the sync degrades to
            # whole-instance.
            resp = await client.post(
                f"{url}/api/reporting-sync/sync/batch",
                params={"namespace": namespace},
                headers={"X-API-Key": api_key},
            )
            logger.info(
                "Triggered reporting batch sync for namespace %s: HTTP %s",
                namespace, resp.status_code,
            )
            return resp.is_success
    except Exception:
        logger.warning(
            "Could not trigger reporting batch sync for namespace %s (non-fatal)",
            namespace, exc_info=True,
        )
        return False


# Sentinel placed on the queue after the producer finishes (success or
# failure) so consumers know to stop awaiting. Using a module-level singleton
# keeps type narrowing simple (``event is _SENTINEL``).
class _Sentinel:
    """End-of-stream marker."""


_SENTINEL: _Sentinel = _Sentinel()

# Type of the coroutine function that runs a backup/restore/validation/import
# job. Receives a progress_callback it must call at phase boundaries; raises on
# failure.
AsyncRunner = Callable[[Callable[[ProgressEvent], None]], Awaitable[Any]]

# Per-job in-process state (process-local by design — see module docstring).
_job_queues: dict[str, asyncio.Queue[ProgressEvent | _Sentinel]] = {}
_job_tasks: dict[str, asyncio.Task[None]] = {}


async def _persist_event(job_id: str, event: ProgressEvent) -> None:
    """Apply a ProgressEvent to the BackupJob MongoDB record.

    Every write here is field-scoped (atomic $set / $push), never a
    full-document save. This pipeline runs concurrently with detached
    writers on the same record — the validation back-link, the archive
    lifecycle hook, any future follow-up — and a full save from a copy
    loaded before their write silently erases it. That lost-update class
    bit twice (the result null-out, the back-link clobber) before the
    remaining sites here were converted; each writer now touches exactly
    the fields it owns, so interleaving cannot destroy another's write.
    """
    job = await BackupJob.find_one(BackupJob.job_id == job_id)
    if job is None:
        logger.warning("BackupJob %s disappeared while streaming progress", job_id)
        return

    # Warnings accumulate on the job record instead of overwriting the
    # rolling phase/message — a completed job with warnings succeeded; the
    # warnings say what to double-check (e.g. reporting parity incomplete).
    # An atomic push: two warnings landing concurrently both survive, and
    # nothing else on the record is touched.
    if event.phase == "warning":
        await job.update(Push({BackupJob.warnings: event.message}))
        return

    fields: dict[Any, Any] = {
        BackupJob.phase: event.phase,
        BackupJob.message: event.message,
    }

    # Transition from PENDING to RUNNING on the first non-warning event of the
    # run that lands: the 'start' event, or any later one when that write was
    # lost, so a lost 'start' does not leave the run PENDING once its next
    # event lands (the reconciler owes a restore follow-ups only when it reads
    # RUNNING). A warning is handled above this step and returns having only
    # appended to `warnings`, so a record whose run emitted nothing but
    # warnings still reads PENDING. Terminal events set their own status. The
    # read-then-set is safe single-writer: the per-job queue serializes this
    # pipeline's events in-process.
    if job.status == BackupJobStatus.PENDING and event.phase not in ("complete", "error"):
        fields[BackupJob.status] = BackupJobStatus.RUNNING
        fields[BackupJob.started_at] = datetime.now(UTC)

    # Percent is preserved on error events (which carry None) so the UI
    # doesn't snap back to 0% on failure — simply not written here.
    if event.percent is not None:
        fields[BackupJob.percent] = event.percent

    if event.phase == "complete":
        fields.update(_complete_fields(job, event))
        if _restore_wrote(job):
            # Persist the terminal state BEFORE scheduling the follow-ups —
            # they read the record and must see it terminal. (The write
            # being field-scoped already protects the validation back-link
            # from being clobbered; the ordering keeps the follow-ups from
            # observing a job that still looks RUNNING.)
            await job.set(fields)
            _schedule_restore_follow_ups(job, event)
            return
    elif event.phase == "error":
        fields.update(_error_fields(event))

    await job.set(fields)


def _complete_fields(job: BackupJob, event: ProgressEvent) -> dict[Any, Any]:
    """The fields a 'complete' event sets on its job."""
    fields: dict[Any, Any] = {
        BackupJob.status: BackupJobStatus.COMPLETE,
        BackupJob.percent: 100.0,
        BackupJob.completed_at: datetime.now(UTC),
        BackupJob.running_restore: None,
    }
    # A structured outcome rides on the terminal event rather than being
    # written separately afterwards. Saving it in a second pass raced this
    # one: the consumer had already loaded the record, so its save put the
    # result back to null. Observed exactly that on a live dry run.
    if event.details:
        fields[BackupJob.result] = dict(event.details)
    # Populate archive_size from disk if the archive is a local file. The
    # API layer set archive_path at job creation but cannot know the size
    # until the worker writes the file. An archive the lifecycle hook has
    # already moved into the bucket had its size recorded by the move.
    if job.archive_path and job.archive_backend == "local":
        with contextlib.suppress(OSError):
            fields[BackupJob.archive_size] = Path(job.archive_path).stat().st_size
    return fields


def _restore_wrote(job: BackupJob) -> bool:
    """A restore that writes (not a dry run): its follow-ups are due once it
    completes, or once it is found interrupted while RUNNING.

    A dry run gets neither the sync nor the validation. It wrote nothing, so
    there is nothing to sync and nothing to verify — and a preview that
    spawns follow-up jobs against a namespace it did not create is not a
    preview. Observed doing exactly that: a dry run into a non-existent
    namespace produced a validation job reporting "healthy, 0 documents".
    """
    return bool(
        job.kind == BackupJobKind.RESTORE
        and job.namespace
        and not job.options.get("dry_run")
    )


def _schedule_restore_follow_ups(job: BackupJob, event: ProgressEvent) -> None:
    """After a restore that wrote: a reporting batch sync per namespace it
    wrote, and a validation of what it wrote.

    The restore engine writes directly to MongoDB and bypasses the NATS event
    path that reporting-sync normally subscribes to, so each namespace the
    restore WROTE is synced — a multi-target fresh restore (namespace_map
    with several targets) needs each target synced; job.namespace alone
    would cover only the first. A plain or merge restore has already
    triggered and waited on the sync of each namespace in its count phase
    (listed in the complete event's reporting_synced); triggering again here
    would re-sync every template from scratch — a second full pass per
    restore.

    A restore validates nothing while writing, so the validation is the only
    thing that would notice a dangling reference or an identity hash that no
    longer matches its data. It runs as its own job and the restore does not
    wait for it — the data is committed either way, and blocking a fast
    restore on verification would defeat the point.
    """
    already = set((event.details or {}).get("reporting_synced") or [])
    for target in dict.fromkeys(job.namespaces or [job.namespace]):
        if target not in already:
            _track(asyncio.ensure_future(_trigger_reporting_batch_sync(target)))
    _track(asyncio.ensure_future(trigger_validation_for(job)))


def _error_fields(event: ProgressEvent) -> dict[Any, Any]:
    """The fields an 'error' event sets on its job.

    A failure with a structured account (result_kind names it) keeps it on
    the record: the message is a summary, the result the detail.
    """
    fields: dict[Any, Any] = {
        BackupJob.status: BackupJobStatus.FAILED,
        BackupJob.error: event.message,
        BackupJob.completed_at: datetime.now(UTC),
        BackupJob.running_restore: None,
    }
    if event.details and event.details.get("result_kind"):
        fields[BackupJob.result] = {k: v for k, v in event.details.items() if k != "type"}
    return fields


# Attempts, and the pause before each retry, for writing an event to the
# job record. A terminal event is retried: losing it turns a finished run
# into a failed one. So is 'start', the write that marks the run RUNNING.
_TERMINAL_PERSIST_DELAYS = (0.5, 1.0, 2.0)


async def _persist_with_retry(job_id: str, event: ProgressEvent) -> bool:
    """Write the event to the job record; True once it is written. A
    progress event gets one attempt; 'start' and a terminal one are retried."""
    delays = _TERMINAL_PERSIST_DELAYS if event.phase in ("start", "complete", "error") else ()
    for delay in (*delays, None):
        try:
            await _persist_event(job_id, event)
            return True
        except Exception:
            logger.exception("Failed to persist %s event for %s", event.phase, job_id)
        if delay is not None:
            await asyncio.sleep(delay)
    if event.phase == "error" and event.details:
        # A failure's structured account can be what the record cannot take
        # (a refused merge's incompatibilities, carrying both sides' schemas,
        # can outgrow a MongoDB document). The failure itself still belongs
        # on the record: written once more without the account, and saying
        # so, it does not fall back to a message that only says it was lost.
        logger.error("Job %s: result not stored on its record: %s", job_id, event.details)
        lean = event.model_copy(update={
            "details": None,
            "message": (
                f"{event.message} (The detailed result could not be stored on "
                "the job record; the document-store log has it.)"
            ),
        })
        try:
            await _persist_event(job_id, lean)
            return True
        except Exception:
            logger.exception("Failed to persist the lean error event for %s", job_id)
    return False


def _no_terminal_state_message(
    unpersisted: ProgressEvent | None, follow_ups: str = "",
) -> str:
    """Why a job is marked FAILED with no terminal state on its record.

    ``follow_ups`` is used for a lost completion only: the account of what
    was started for a restore that writes (_start_follow_ups_now), or that
    the record could not be read to tell whether the job owed any
    (_lost_completion_follow_ups); empty otherwise."""
    if unpersisted is None:
        return "worker terminated without terminal event"
    if unpersisted.phase == "complete":
        return (
            "the run completed, but its terminal state could not be written to "
            f"the job record{'; ' + follow_ups if follow_ups else ''}: {unpersisted.message}"
        )
    return f"the run failed, and its failure could not be written to the job record: {unpersisted.message}"


async def _mark_failed(job_id: str, error: str) -> None:
    """Persist a terminal FAILED state for a job whose run ended without
    its record taking a terminal event."""
    job = await BackupJob.find_one(BackupJob.job_id == job_id)
    if job is None:
        return
    await job.set({
        BackupJob.status: BackupJobStatus.FAILED,
        BackupJob.error: error,
        BackupJob.phase: "error",
        BackupJob.completed_at: datetime.now(UTC),
        BackupJob.running_restore: None,
    })


async def _settle_unfinished(job_id: str, error: str) -> None:
    """Mark FAILED a job whose run has ended while its record still reads
    PENDING or RUNNING: no runner is left to move it on, so left as it is
    it would look alive until a restart (and DELETE refuses a live job).

    Retried like a terminal event: this is the write that runs when the
    terminal one could not be made, so it meets the same outage."""
    for delay in (*_TERMINAL_PERSIST_DELAYS, None):
        try:
            job = await BackupJob.find_one(BackupJob.job_id == job_id)
            if job is not None and job.status in (
                BackupJobStatus.PENDING, BackupJobStatus.RUNNING,
            ):
                await _mark_failed(job_id, error)
            return
        except Exception:
            logger.exception("Failed to mark job %s failed", job_id)
        if delay is not None:
            await asyncio.sleep(delay)


async def _start_follow_ups_now(job: BackupJob, event: ProgressEvent) -> str:
    """Start a writing restore's follow-ups when no terminal write will start
    them (its terminal event could not be written, or the process running it
    ended), waiting for each, and say what started.

    The usual path starts them detached once the record is terminal. Here the
    record never took the terminal state, so the job's error is the only place
    an operator learns whether the namespace was synced and verified: it
    names what started and what to run by hand."""
    already = set((event.details or {}).get("reporting_synced") or [])
    targets = [t for t in dict.fromkeys(job.namespaces or [job.namespace]) if t not in already]
    not_synced = [t for t in targets if not await _trigger_reporting_batch_sync(t)]
    validations = await trigger_validation_for(job)
    return _follow_up_account(bool(targets), not_synced, validations)


def _follow_up_account(synced_any: bool, not_synced: list[str], validations: list[str]) -> str:
    """What _start_follow_ups_now started, and how to run what it could not."""
    parts = []
    if synced_any:
        parts.append(
            f"reporting sync could not be started for {', '.join(not_synced)} "
            "(POST /api/reporting-sync/sync/batch?namespace=<ns>)"
            if not_synced else "reporting sync started"
        )
    parts.append(
        f"validation started ({', '.join(validations)})" if validations
        else "validation could not be started "
        "(POST /api/document-store/backup/namespaces/<ns>/validate)"
    )
    return "; ".join(parts)


async def _lost_completion_follow_ups(created: BackupJob | None, event: ProgressEvent) -> str:
    """For a completion the record could not take: start what a restore
    that wrote owes, and say what happened; "" for a job that owes nothing."""
    if created is None:
        return (
            "the job record could not be read either, so if this is a restore, "
            "its reporting sync and validation were not started"
        )
    if _restore_wrote(created):
        return await _start_follow_ups_now(created, event)
    return ""


_TERMINATED = "Process terminated during execution (pod restart)"


def _terminated_import_error(job: BackupJob) -> str:
    """A terminated import's account of itself, from the counts its runner
    persisted as it went.

    Each row it wrote is a committed document on the ordinary create path, so
    what it wrote stands and nothing needs rolling back — but "the process
    died" alone cannot tell a caller whether that was 12,000 rows or none, and
    an import keeps its parsed rows only in memory, so the run cannot be
    resumed from here. Before the counts were persisted the record said only
    that it stopped, and the caller had to count the template's documents to
    learn what a job it started had done.
    """
    report = job.result or {}
    written = report.get("succeeded")
    if report.get("result_kind") != "import_report" or not isinstance(written, int):
        return (
            f"{_TERMINATED}; how many rows it had written was not recorded — "
            "count the documents of the template it was importing into"
        )
    return (
        f"{_TERMINATED}; at least {written} of {report.get('total_rows')} row(s) had "
        f"been written and stand as documents, and {report.get('failed', 0)} had "
        "failed, as of its last recorded count (counts are recorded after each "
        "batch of rows, so some rows after them may have been written too); the "
        "rest were not attempted. The run cannot be resumed: re-send "
        "the file, noting that a template without identity_fields appends a second "
        "document per row instead of updating the one already written."
    )


async def reconcile_orphaned_jobs() -> int:
    """At startup, mark FAILED every job a previous process left PENDING or
    RUNNING (OOMKill, node drain, crash): no worker in this process will
    finish it, and left as it is the job would look alive forever. Returns
    how many.

    A restore that was RUNNING may have committed data before the process
    ended, and that data is in MongoDB unsynced and unverified; this is the
    last point anything knows it. Its reporting sync and validation are
    started here, in the background, so startup never waits on
    reporting-sync; the job is marked FAILED first, and its error then names
    what started. A PENDING job's record took no event of its run except
    perhaps a warning (a warning only appends to `warnings`; the first other
    event that lands marks it RUNNING, and 'start' is retried), so it owes
    nothing.

    A completed restore whose terminal write and settle write both failed
    (a sustained MongoDB outage) also reads RUNNING here, though its
    follow-ups were started inline: they are started again. Nothing durable
    could be written in that outage to say otherwise. The cost is a second
    reporting sync of each namespace, the ones a plain or merge restore had
    already synced included, and a second validation: both are idempotent,
    so only time is lost.

    Failing it also frees the instance for the next restore: a restore the
    process left running no longer counts as one (running_restore).

    An import that was RUNNING gets the counts its runner persisted as it
    went into its error, since the rows it wrote are committed and the rest
    are not: the caller needs to know which of the two it is left with.

    This is only right because document-store runs as ONE process per
    install (one replica, one uvicorn worker, and on k8s the Recreate
    strategy, so an update stops the old pod before it starts the new one):
    a job no worker here holds can then only belong to a process that is
    gone. With a second process, one process's start would fail the other's
    live jobs and free the restore claim while that restore still writes.
    The component declares single_process and the deployer's tests keep the
    install at one process; running more needs an owner and heartbeat lease
    here first."""
    jobs = await BackupJob.find(
        {"status": {"$in": [BackupJobStatus.RUNNING, BackupJobStatus.PENDING]}},
    ).to_list()
    for job in jobs:
        error = _TERMINATED
        owes_follow_ups = job.status == BackupJobStatus.RUNNING and _restore_wrote(job)
        if owes_follow_ups:
            error = f"{_TERMINATED}; its reporting sync and validation are being started"
        elif job.kind == BackupJobKind.IMPORT and job.status == BackupJobStatus.RUNNING:
            error = _terminated_import_error(job)
        await job.set({
            BackupJob.status: BackupJobStatus.FAILED,
            BackupJob.phase: "error",
            BackupJob.error: error,
            BackupJob.completed_at: datetime.now(UTC),
            BackupJob.running_restore: None,
        })
        if owes_follow_ups:
            _track(asyncio.ensure_future(_reconciled_follow_ups(job)))
    return len(jobs)


async def _reconciled_follow_ups(job: BackupJob) -> None:
    """An interrupted restore's follow-ups, started after startup marked it
    FAILED; its error then says what started and what to run by hand."""
    try:
        follow_ups = await _start_follow_ups_now(job, ProgressEvent(phase="complete", message=""))
        await job.set({BackupJob.error: f"{_TERMINATED}; {follow_ups}"})
    except Exception:
        logger.exception("Follow-ups of interrupted restore %s could not be started", job.job_id)


class RestoreAlreadyRunningError(Exception):
    """Another restore is writing on this instance (one at a time)."""

    def __init__(self, running_job_id: str | None):
        self.running_job_id = running_job_id
        if running_job_id:
            which = f"Restore job {running_job_id}"
            status = f" (GET /api/document-store/backup/jobs/{running_job_id} shows its status)"
        else:
            which, status = "Another restore job", ""
        super().__init__(
            f"{which} is running on this instance, and one restore or merge runs "
            f"at a time: start this one when it has finished{status}. A dry run "
            "is not held back."
        )


async def insert_restore_job(job: BackupJob) -> None:
    """Insert a restore job's record, refusing while another restore writes.

    One restore or merge (any mode) writes at a time on an instance: two at
    once can each find a file key free and then both write it, the later
    write replacing the earlier one's bytes. A restore that writes carries
    ``running_restore`` from this insert until its record turns terminal,
    and a partial unique index lets only one record carry it, so the check
    and the claim are one atomic write. A dry run writes nothing and claims
    nothing.

    Raises:
        RestoreAlreadyRunningError: another restore holds the claim.
    """
    if not job.options.get("dry_run"):
        job.running_restore = True
    try:
        await job.insert()
    except DuplicateKeyError as exc:
        if RUNNING_RESTORE_INDEX not in str(exc):
            raise
        running = await BackupJob.find_one({"running_restore": True})
        raise RestoreAlreadyRunningError(running.job_id if running else None) from exc


async def _load_job(job_id: str) -> BackupJob | None:
    """The job record, or None when it cannot be read (logged)."""
    try:
        return await BackupJob.find_one(BackupJob.job_id == job_id)
    except Exception:
        logger.exception("Could not load job %s", job_id)
        return None


async def start_async_job(
    job_id: str,
    runner: AsyncRunner,
    *,
    on_event: Callable[[ProgressEvent], Awaitable[None]] | None = None,
) -> asyncio.Task[None]:
    """Kick off a backup, restore, validation or import job.

    Args:
        job_id: The BackupJob.job_id of a previously persisted record.
        runner: A coroutine function that performs the job. It receives a
            progress_callback and is expected to call it at phase
            boundaries. Exceptions become FAILED status.
        on_event: Optional async hook called for every event. A progress
            event reaches it after the event is persisted; a terminal event
            ('complete' or 'error') reaches it BEFORE, so whatever the hook
            settles is settled by the time the record turns terminal. Every
            backup and restore job wires it (validation jobs hold no archive
            and pass none): the archive store settles a job's archive on its
            terminal event (archive_lifecycle_hook) — an upload that can take
            minutes. While it runs the record still reads RUNNING, which
            DELETE refuses; settled after the terminal write instead, a DELETE
            in that window removed the record while the upload went on, and
            the uploaded object was left in the bucket with nothing pointing
            at it.

    Returns:
        The asyncio.Task that consumes the queue. The task completes when
        the runner finishes and the sentinel has been drained.

    Raises:
        ValueError: If a job with this id is already running in this process.
    """
    if job_id in _job_queues:
        raise ValueError(f"Job {job_id} is already running in this worker")

    async def _run_hook(
        hook: Callable[[ProgressEvent], Awaitable[None]] | None, event: ProgressEvent,
    ) -> None:
        if hook is None:
            return
        try:
            await hook(event)
        except Exception:
            logger.exception("on_event hook failed for %s", job_id)

    queue: asyncio.Queue[ProgressEvent | _Sentinel] = asyncio.Queue()
    _job_queues[job_id] = queue

    def callback(event: ProgressEvent) -> None:
        queue.put_nowait(event)

    async def produce() -> None:
        try:
            await runner(callback)
        except Exception as exc:
            logger.exception("Async engine failed for job %s", job_id)
            err_event = ProgressEvent(
                phase="error",
                message=str(exc) or type(exc).__name__,
                # An engine error may carry a structured account of the
                # failure (a refused merge's every incompatibility); it rides
                # the error event to the job record.
                details={
                    "type": type(exc).__name__,
                    **(getattr(exc, "details", None) or {}),
                },
            )
            queue.put_nowait(err_event)
        finally:
            queue.put_nowait(_SENTINEL)

    # The terminal event the run emitted but the record never took, if any.
    unpersisted_terminal: ProgressEvent | None = None
    follow_ups = ""

    async def consume() -> None:
        nonlocal unpersisted_terminal, follow_ups
        # The record as created. A completed restore's follow-ups depend
        # only on fields fixed at creation (kind, namespaces, dry_run), so
        # when its terminal write fails they are started from this copy:
        # the restore's data is committed either way, and without them the
        # namespace never reaches PostgreSQL and is never verified.
        created: BackupJob | None = None
        try:
            created = await _load_job(job_id)
            while True:
                item = await queue.get()
                if isinstance(item, _Sentinel):
                    return
                terminal = item.phase in ("complete", "error")
                if terminal:
                    await _run_hook(on_event, item)
                written = await _persist_with_retry(job_id, item)
                if not written and terminal:
                    unpersisted_terminal = item
                    if item.phase == "complete":
                        follow_ups = await _lost_completion_follow_ups(created, item)
                if not terminal:
                    await _run_hook(on_event, item)
        finally:
            try:
                await _settle_unfinished(
                    job_id, _no_terminal_state_message(unpersisted_terminal, follow_ups),
                )
            finally:
                _job_queues.pop(job_id, None)
                _job_tasks.pop(job_id, None)

    # Launch producer and consumer concurrently. The consumer task is
    # tracked in _job_tasks for status lookup; the producer is detached
    # (it finishes when the export/import is done and emits sentinel).
    # Pin the producer against asyncio GC via _track.
    _track(asyncio.create_task(produce(), name=f"backup-produce-{job_id}"))
    task = asyncio.create_task(consume(), name=f"backup-consume-{job_id}")
    _job_tasks[job_id] = task
    return task


def get_job_task(job_id: str) -> asyncio.Task[None] | None:
    """Return the consumer task for an in-process job, or None."""
    return _job_tasks.get(job_id)


async def wait_for_job(job_id: str, timeout: float | None = None) -> None:
    """Await the consumer task for a job, if it exists in this process."""
    task = _job_tasks.get(job_id)
    if task is None:
        return
    if timeout is None:
        await task
    else:
        await asyncio.wait_for(asyncio.shield(task), timeout=timeout)


# ---------------------------------------------------------------------------
# Direct engine factories (CASE-23 redesign)
#
# These produce AsyncRunner callables that use DirectBackupEngine /
# DirectRestoreEngine with direct motor reads instead of HTTP fan-out.
# ---------------------------------------------------------------------------


def read_archive_restore_scope(archive_path: str | Path) -> tuple[Any, list[str]]:
    """An archive's manifest and the namespaces a restore of it writes.

    The namespaces are chosen by the same rule the restore engine applies
    (``_archive_namespaces``): the manifest's list, or — when the manifest
    names none — the ``namespaces/<prefix>/`` tree of the zip itself. The
    restore route admin-checks exactly this list, so the check covers what
    the engine will write rather than only what the manifest claims.

    Every failure raises; nothing is turned into "no manifest". A malformed
    archive (not a zip, no manifest, a manifest that is not valid JSON or not
    a valid manifest, an unsafe member name, a namespace the manifest lists
    under a name that is not one path segment, "" included) is a typed
    ``ArchiveError`` the route refuses with a 400: a prefix becomes a URL path
    segment of the Registry calls the restore makes, so one like "../x" would
    reach a path the admin check never named. Any other error propagates: a
    permission check must never be skipped because reading the archive failed.

    Lives here (not in the API layer) so ``api/backup.py`` keeps its
    no-toolkit-imports guardrail intact.
    """
    from wip_archive.archive import ArchiveReader
    from wip_archive.paths import safe_segment

    with ArchiveReader(Path(archive_path)) as reader:
        manifest = reader.read_manifest()
        namespaces = manifest.namespace_prefixes() or reader.list_namespaces()
    # The zip's own tree passed the same rule when the reader opened it.
    for prefix in namespaces:
        safe_segment(prefix, "namespace prefix")
    return manifest, namespaces


async def list_all_namespaces() -> list[str]:
    """Every namespace prefix the registry knows (CASE-542 'all' backup).

    Reads the registry's ``namespaces`` collection directly via the shared
    motor client (document-store shares the MongoDB instance). Includes 'wip'.
    """
    db_name = os.getenv("REGISTRY_DATABASE_NAME", "wip_registry")
    client = cast(Any, BackupJob.get_motor_collection().database.client)
    prefixes = await client[db_name]["namespaces"].distinct("prefix")
    return sorted(p for p in prefixes if p)


def make_direct_backup_runner(
    namespaces: str | list[str],
    archive_path: str | Path,
    options: dict[str, Any] | None = None,
) -> AsyncRunner:
    """Build an :data:`AsyncRunner` that backs up one or more namespaces via
    direct Mongo reads (CASE-542). A bare string is accepted for back-compat
    and treated as a single-element list."""
    ns_list = [namespaces] if isinstance(namespaces, str) else list(namespaces)
    opts = dict(options or {})
    backup_dir = os.getenv("WIP_BACKUP_DIR", "/tmp/wip-backups")  # nosec B108  # the container's private /tmp; WIP_BACKUP_DIR overrides it
    Path(backup_dir).mkdir(parents=True, exist_ok=True)

    async def runner(progress_callback: Callable[[ProgressEvent], None]) -> Any:
        from .backup_engine import DirectBackupEngine
        from .file_storage_client import get_file_storage_client, is_file_storage_enabled

        mongo_client = cast(Any, BackupJob.get_motor_collection().database.client)
        storage = get_file_storage_client() if is_file_storage_enabled() else None
        engine = DirectBackupEngine(mongo_client, storage, progress_callback)
        await engine.run_backup(
            ns_list,
            Path(archive_path),
            include_files=opts.get("include_files", False),
            skip_documents=opts.get("skip_documents", False),
            include_inactive_templates=opts.get("include_inactive_templates", False),
            tmp_dir=Path(backup_dir),
        )

    return runner


# Issues stored on the job record. A namespace with a systematic problem
# produces one issue per document; the full set belongs in a re-run with the
# endpoint, not in a job record other endpoints page through.
VALIDATION_ISSUE_SAMPLE = 50


def make_validation_runner(
    job_id: str,
    namespace: str,
    options: dict[str, Any] | None = None,
) -> AsyncRunner:
    """Build an :data:`AsyncRunner` that verifies one namespace's integrity.

    Restore writes without validating — deliberately, for speed — so this is
    where a restored namespace gets checked: every reference resolves, and
    every identity hash still matches its own document's data.

    The outcome lands on the job record rather than being returned, because
    the caller is an HTTP client that already left with a job id.
    """
    opts = dict(options or {})

    async def runner(progress_callback: Callable[[ProgressEvent], None]) -> Any:
        from .integrity_service import check_all_documents

        progress_callback(ProgressEvent(
            phase="start",
            message=f"Validating namespace '{namespace}'",
            percent=0,
        ))

        def on_progress(checked: int, total: int) -> None:
            progress_callback(ProgressEvent(
                phase="phase_validate",
                message=f"[{namespace}] checked {checked}/{total} document(s)",
                percent=min(round(checked / total * 95, 1), 95.0) if total else 95.0,
                current=checked,
                total=total,
            ))

        result = await check_all_documents(
            namespace=namespace,
            check_term_refs=opts.get("check_term_refs", True),
            check_identity=opts.get("check_identity", True),
            limit=opts.get("limit", 0),
            progress=on_progress,
        )

        # A namespace with problems is a completed job with findings, not a
        # failed one: the check ran, and its answer is the deliverable.
        if result.status != "healthy":
            progress_callback(ProgressEvent(
                phase="warning",
                message=(
                    f"[{namespace}] integrity {result.status}: "
                    f"{result.summary.documents_with_issues} document(s) with "
                    f"issues out of {result.summary.documents_checked} checked"
                    + (
                        f"; checks not run: {result.summary.checks_not_run}"
                        if result.summary.checks_not_run else ""
                    )
                ),
            ))
            # A validation spawned by a restore reports on THAT restore's
            # outcome, but it runs as its own job after the restore already
            # completed — a caller who polled the restore job to completion
            # and read warnings=[] never learns the restored data is broken
            # (dangling references restore silently). Mirror the finding onto
            # the triggering restore job so its durable record carries the
            # pointer. Atomic push, same idiom as the progress consumer:
            # nothing else on the parent record is touched.
            triggered_by = opts.get("triggered_by")
            if triggered_by:
                parent = await BackupJob.find_one(
                    BackupJob.job_id == triggered_by
                )
                if parent is not None:
                    await parent.update(Push({BackupJob.warnings: (
                        f"post-restore validation found integrity "
                        f"{result.status} in '{namespace}' "
                        f"({result.summary.documents_with_issues} document(s) "
                        f"with issues) — see validation job {job_id}"
                    )}))

        # The integrity result rides the terminal event, the same fix the
        # dry-run path already received: writing it in a separate second
        # pass raced the consumer's per-event load-modify-save — the save
        # landed inside an in-flight progress event's persist window and
        # that event's full save put the result back to null. Small jobs
        # lost it almost always (their tail events were still draining);
        # long jobs survived (queue empty by save time). result_kind
        # discriminates this payload from the restore dry-run plan that
        # shares the job.result field.
        progress_callback(ProgressEvent(
            phase="complete",
            message=(
                f"[{namespace}] validation complete — {result.status}, "
                f"{result.summary.documents_checked} document(s) checked"
            ),
            percent=100,
            details={
                "result_kind": "namespace_integrity",
                "status": result.status,
                "summary": result.summary.model_dump(),
                "issues": [
                    issue.model_dump()
                    for issue in result.issues[:VALIDATION_ISSUE_SAMPLE]
                ],
                "issues_truncated": max(
                    0, len(result.issues) - VALIDATION_ISSUE_SAMPLE
                ),
            },
        ))

    return runner


async def trigger_validation_for(restore_job: BackupJob) -> list[str]:
    """Start a validation job per namespace a restore wrote, and link them.

    One job per namespace rather than one for the archive: a multi-namespace
    restore's namespaces are verified independently, and a single combined
    result would not say which of them is unhealthy.

    Best-effort. A restore that succeeded must not be reported as failed
    because its follow-up check could not be started.
    """
    namespaces = restore_job.namespaces or (
        [restore_job.namespace] if restore_job.namespace else []
    )
    started: list[str] = []
    for namespace in namespaces:
        job_id = f"val-{uuid.uuid4().hex[:16]}"
        try:
            job = BackupJob(
                job_id=job_id,
                kind=BackupJobKind.VALIDATE,
                namespace=namespace,
                namespaces=[namespace],
                options={"triggered_by": restore_job.job_id},
                created_by=restore_job.created_by,
            )
            await job.insert()
            await start_async_job(
                job_id,
                # triggered_by reaches the runner so a non-healthy result can
                # be mirrored onto the restore job's warnings — the job
                # record's options alone are invisible to the runner.
                make_validation_runner(
                    job_id, namespace,
                    {"triggered_by": restore_job.job_id},
                ),
            )
            started.append(job_id)
        except Exception:
            logger.warning(
                "Could not start validation for namespace %s after restore %s",
                namespace, restore_job.job_id, exc_info=True,
            )
            continue
        # The restore's provenance record points at the job that verifies
        # what it wrote, so a reader goes from "restored from X" to the
        # verdict without matching on times.
        try:
            # The engine writes these rows through the raw client, so link
            # them through the same collection handle.
            from .backup_engine import PROVENANCE_COLLECTION

            db_name, coll_name = PROVENANCE_COLLECTION
            client = BackupJob.get_motor_collection().database.client
            await client[db_name][coll_name].update_many(
                {
                    "namespace": namespace,
                    "restore_job_id": restore_job.job_id,
                    "inherited": False,
                },
                {"$set": {"validation_job_id": job_id}},
            )
        except Exception:
            logger.warning(
                "Could not link validation job %s to the provenance of restore %s",
                job_id, restore_job.job_id, exc_info=True,
            )

    if started:
        # Atomic field update: this task runs detached from the progress
        # pipeline, concurrent with the archive lifecycle hook — a full save
        # from either side erases the other's fields.
        fresh = await BackupJob.find_one(BackupJob.job_id == restore_job.job_id)
        if fresh is not None:
            await fresh.set({BackupJob.validation_job_ids: started})
    return started


def make_direct_restore_runner(
    archive_path: str | Path,
    options: dict[str, Any] | None = None,
    job_id: str | None = None,
    *,
    requester: RestoreRequester,
) -> AsyncRunner:
    """Build an :data:`AsyncRunner` that writes ``archive_path`` into MongoDB.

    ``options['mode']`` picks the engine entry point: ``restore`` inserts an
    archive into an empty namespace preserving every id, ``merge`` reconciles
    it against a namespace that already holds data, and ``fresh`` re-mints
    every identity so a namespace can be restored beside the one it came from.
    They differ in preconditions and in what they do on a collision, so each
    takes its own parameter set — an option reaching the wrong mode is
    rejected at the API surface rather than dropped here.

    ``requester`` is who started the restore: a namespace the restore creates
    is created as them, so the Registry's rules for who may create it apply.
    It is required so that no caller can run a restore as the service by
    leaving it out; the key it holds stays in memory, never on the job.
    """
    opts = dict(options or {})

    async def runner(progress_callback: Callable[[ProgressEvent], None]) -> Any:
        from .backup_engine import DirectRestoreEngine
        from .file_storage_client import get_file_storage_client, is_file_storage_enabled
        from .reporting_client import ReportingSyncClient

        mongo_client = cast(Any, BackupJob.get_motor_collection().database.client)
        storage = get_file_storage_client() if is_file_storage_enabled() else None
        # The job record names who started the restore; the provenance
        # record each namespace gets carries both.
        job = await BackupJob.find_one(BackupJob.job_id == job_id) if job_id else None
        engine = DirectRestoreEngine(
            mongo_client, storage, progress_callback,
            reporting_client=ReportingSyncClient(),
            job_id=job_id,
            actor=job.created_by if job is not None else None,
            requester=requester,
        )

        if opts.get("mode") == "fresh":
            await engine.run_remap(
                Path(archive_path),
                target_namespace=opts.get("target_namespace", ""),
                namespace_map=opts.get("namespace_map"),
                skip_documents=opts.get("skip_documents", False),
                skip_files=opts.get("skip_files", False),
                batch_size=opts.get("batch_size", 500),
                dry_run=opts.get("dry_run", False),
                drop_unresolved_edges=opts.get("drop_unresolved_edges", False),
                allow_failed_verify=opts.get("allow_failed_verify", False),
                drop_stale_reporting=opts.get("drop_stale_reporting", False),
            )
            return
        if opts.get("mode") == "merge":
            await engine.run_merge(
                Path(archive_path),
                target_namespace=opts.get("target_namespace", ""),
                on_clash=opts.get("on_clash", "skip"),
                older_versions=opts.get("older_versions", "retire"),
                add_missing=opts.get("add_missing", False),
                extend_terminologies=opts.get("extend_terminologies", False),
                align_templates=opts.get("align_templates", False),
                carry_retirements=opts.get("carry_retirements", False),
                skip_documents=opts.get("skip_documents", False),
                skip_files=opts.get("skip_files", False),
                batch_size=opts.get("batch_size", 500),
                dry_run=opts.get("dry_run", False),
                drop_unresolved_edges=opts.get("drop_unresolved_edges", False),
                allow_failed_verify=opts.get("allow_failed_verify", False),
                namespace_map=opts.get("namespace_map"),
            )
            return
        await engine.run_restore(
            Path(archive_path),
            target_namespace=opts.get("target_namespace", ""),
            skip_documents=opts.get("skip_documents", False),
            skip_files=opts.get("skip_files", False),
            batch_size=opts.get("batch_size", 500),
            drop_stale_reporting=opts.get("drop_stale_reporting", False),
            dry_run=opts.get("dry_run", False),
            allow_missing_identity=opts.get("allow_missing_identity", False),
            drop_unresolved_edges=opts.get("drop_unresolved_edges", False),
            allow_failed_verify=opts.get("allow_failed_verify", False),
        )

    return runner
