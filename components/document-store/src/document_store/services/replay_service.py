"""Event replay service — replays stored documents as NATS events."""

import asyncio
import contextlib
import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Any, cast

logger = logging.getLogger(__name__)

# How long an unconsumed replay event stays in its NATS stream.
REPLAY_STREAM_MAX_AGE_SECONDS = 24 * 60 * 60
# Every stream this service owns carries this prefix; the startup sweep only
# ever deletes streams it starts.
REPLAY_STREAM_PREFIX = "WIP_REPLAY_"
# Finished sessions kept readable (status, error) before the oldest are forgotten.
KEEP_FINISHED_SESSIONS = 50
# How long the startup sweep waits for NATS before it logs that it is still waiting.
SWEEP_WAIT_NOTICE_SECONDS = 60.0


async def _stream_names(js: Any) -> tuple[list[str], Exception | None]:
    """The stream names NATS holds, and the error that stopped the listing
    (None when it finished). ``streams_info`` answers one page (a list, not
    an iterator, with no total), so the offset walks until a page comes back
    empty; that last empty page is how the walk knows it is done. A page that
    fails ends the walk with the names the earlier pages gave."""
    names: list[str] = []
    while True:
        try:
            page = await js.streams_info(offset=len(names))
        except Exception as e:
            return names, e
        if not page:
            return names, None
        names.extend(info.config.name for info in page)


async def _sweepable_names(js: Any) -> list[str] | None:
    """The stream names the startup sweep may act on: every name when the
    listing finished, the names gathered before a page failed (logged), or
    None when the first page failed (logged)."""
    names, error = await _stream_names(js)
    if error is None:
        return names
    if not names:
        logger.warning(f"Replay stream sweep could not list NATS streams: {error}")
        return None
    logger.warning(
        f"Replay stream sweep: the NATS stream listing stopped after "
        f"{len(names)} stream(s) ({error}); sweeping those"
    )
    return names


class ReplayService:
    """Manages replay sessions that publish stored documents as NATS events."""

    def __init__(self):
        self._sessions: dict[str, Any] = {}  # session_id -> ReplaySession
        self._tasks: dict[str, asyncio.Task] = {}
        self._pause_flags: dict[str, asyncio.Event] = {}  # cleared = paused
        self._stream_deletes: set[asyncio.Task] = set()

    @staticmethod
    def _latest_docs_pipeline(
        replay_filter: Any,
        *,
        count_only: bool = False,
        skip: int | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Aggregation selecting the LATEST version row per document_id.

        "Latest" is computed, never persisted: a document is version rows
        sharing a document_id, and no row carries a latest flag — the read
        path derives it by comparing versions. Filtering on a persisted
        flag therefore matches nothing (this service did exactly that for
        its whole life, so replay never found a single document). The
        pipeline mirrors the read path instead: match the filter, then per
        document_id keep the highest-version matching row — the same
        semantics the exporter's client-side dedup applies.

        One helper for BOTH the precondition count and the publish scan —
        two hand-rolled copies of this query is how they drift apart.
        """
        match: dict[str, Any] = {
            "status": replay_filter.status,
            "namespace": replay_filter.namespace,
        }
        if replay_filter.template_id:
            match["template_id"] = replay_filter.template_id
        if replay_filter.template_value:
            match["template_value"] = replay_filter.template_value

        if count_only:
            # How many documents, not which version of each: no sort and no
            # row bodies, so the count never meets the in-memory sort limit.
            return [
                {"$match": match},
                {"$group": {"_id": "$document_id"}},
                {"$count": "total"},
            ]
        pipeline: list[dict[str, Any]] = [
            {"$match": match},
            {"$sort": {"document_id": 1, "version": -1}},
            {"$group": {"_id": "$document_id", "doc": {"$first": "$$ROOT"}}},
        ]
        pipeline.append({"$replaceRoot": {"newRoot": "$doc"}})
        # Deterministic order so skip/limit pagination never repeats or
        # drops a document across batches.
        pipeline.append({"$sort": {"document_id": 1}})
        if skip:
            pipeline.append({"$skip": skip})
        if limit is not None:
            pipeline.append({"$limit": limit})
        return pipeline

    async def start_replay(
        self,
        filter_config: dict,
        throttle_ms: int = 10,
        batch_size: int = 100,
    ) -> dict:
        """Start a new replay session."""
        from ..models.replay import ReplayFilter, ReplaySession
        from .nats_client import get_jetstream

        _jetstream = get_jetstream()
        if not _jetstream:
            raise RuntimeError("NATS not connected — cannot start replay")

        session_id = str(uuid.uuid4())[:8]
        replay_filter = ReplayFilter(**filter_config) if isinstance(filter_config, dict) else filter_config

        stream_name = f"{REPLAY_STREAM_PREFIX}{session_id.upper()}"
        subject_prefix = f"wip.replay.{session_id}"

        # Count matching documents — distinct document_ids whose latest
        # matching version would be published, via the shared pipeline.
        from ..models.document import Document
        count_rows = await Document.get_motor_collection().aggregate(
            self._latest_docs_pipeline(replay_filter, count_only=True), allowDiskUse=True,
        ).to_list(None)
        total_count = count_rows[0]["total"] if count_rows else 0

        if total_count == 0:
            # Name the filter that ran: a bare "no documents match" reads as
            # data loss to a caller who can see the documents (a filer once
            # diagnosed a healthy 3,792-doc namespace as replay-blind from
            # this message alone).
            applied = (
                f"namespace={replay_filter.namespace!r}, "
                f"status={replay_filter.status!r}"
                + (f", template_id={replay_filter.template_id!r}" if replay_filter.template_id else "")
                + (f", template_value={replay_filter.template_value!r}" if replay_filter.template_value else "")
            )
            raise ValueError(f"No documents match the replay filter ({applied})")

        # Create NATS stream for replay
        from nats.js.api import RetentionPolicy, StorageType, StreamConfig
        try:
            await _jetstream.add_stream(
                StreamConfig(
                    name=stream_name,
                    subjects=[f"{subject_prefix}.>"],
                    retention=RetentionPolicy.WORK_QUEUE,
                    storage=StorageType.MEMORY,
                    max_msgs=total_count + 10,
                    # Unconsumed replay events expire on their own, so a stream
                    # nobody drains (or one a pod restart orphaned, out of reach
                    # of cancel) does not hold its documents in NATS memory.
                    max_age=REPLAY_STREAM_MAX_AGE_SECONDS,
                )
            )
        except Exception as e:
            # The replay cannot run without its stream: an outage of NATS,
            # reported as one (the route answers 503), never a session that
            # will publish into nothing.
            raise RuntimeError(
                f"NATS could not create the replay stream {stream_name}: {e}"
            ) from e

        session = ReplaySession(
            session_id=session_id,
            filter=replay_filter,
            stream_name=stream_name,
            subject_prefix=subject_prefix,
            total_count=total_count,
            throttle_ms=throttle_ms,
            batch_size=batch_size,
        )

        self._evict_finished()
        self._sessions[session_id] = session

        # Create pause flag (set = running, cleared = paused)
        pause_event = asyncio.Event()
        pause_event.set()  # Start running
        self._pause_flags[session_id] = pause_event

        # Launch async task
        task = asyncio.create_task(self._publish_replay(session_id))
        self._tasks[session_id] = task

        return session.model_dump(mode="json")

    def _evict_finished(self) -> None:
        """Forget finished sessions beyond the newest KEEP_FINISHED_SESSIONS:
        state kept for every session ever started grew without bound. A
        session that just finished stays readable for a while.

        Forgetting a session also frees its NATS stream: once the session is
        gone from the API's reach no one can list or cancel it, so
        leaving the stream behind would hold its name and any undelivered
        events until the age-out. A cancelled session's stream was deleted
        by the cancel, so it is not deleted again. Completion does not delete
        the stream: it stays until its session is forgotten here or its
        messages age out. Subscribers receive replay events live on
        ``wip.replay.<session>.>``; none of them can read the stream itself."""
        from ..models.replay import ReplayStatus
        finished = [
            sid for sid, s in self._sessions.items()
            if s.status in (ReplayStatus.COMPLETED, ReplayStatus.CANCELLED, ReplayStatus.FAILED)
        ]
        for sid in finished[: max(0, len(finished) - KEEP_FINISHED_SESSIONS)]:
            session = self._sessions.pop(sid, None)
            self._tasks.pop(sid, None)
            self._pause_flags.pop(sid, None)
            if session is not None and session.status != ReplayStatus.CANCELLED:
                self._schedule_stream_delete(session.stream_name)

    def _schedule_stream_delete(self, stream_name: str) -> None:
        """Delete a stream from this synchronous path; the delete itself logs
        and swallows its own failure, so eviction never breaks a start. With
        no running loop (a synchronous caller) there is nothing to schedule
        into, and the coroutine is closed rather than left dangling."""
        pending = self._cleanup_stream(stream_name)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            pending.close()
            return
        task = loop.create_task(pending)
        # Held so the task is not garbage-collected mid-flight (RUF006); the
        # done-callback keeps the set from growing with finished deletes.
        self._stream_deletes.add(task)
        task.add_done_callback(self._stream_deletes.discard)

    async def sweep_orphan_streams(self) -> int | None:
        """Delete replay streams left behind by an earlier run of this process.

        Session state lives only in memory: after a restart no session can be
        listed, resumed or cancelled, so every WIP_REPLAY_* stream NATS still
        holds is unreachable. Cancel and eviction delete only the streams of
        sessions this process knows, so without this sweep those streams
        accumulate for the whole age-out window. Streams of
        sessions this process knows when the listing ends are left alone,
        including a session started while the listing ran. A listing that
        fails partway is logged, and the names it gave are swept. Returns how
        many streams were deleted (a delete NATS refused is logged and not
        counted), or None when NATS could not be asked (not connected, or the
        listing's first page failed, which is logged): startup does not fail
        on it, and nothing reports "deleted 0" for a sweep that never looked.

        One process owns every replay stream: document-store runs as a single
        replica on every target, and the sessions live in its memory. A second
        replica would sweep the first one's live streams."""
        from .nats_client import get_jetstream

        js = get_jetstream()
        if js is None:
            return None
        names = await _sweepable_names(js)
        if names is None:
            return None
        # Read after the listing: a session started while it ran has its
        # stream listed and must count as live.
        live = {session.stream_name for session in self._sessions.values()}
        orphans = [
            name for name in names
            if name and name.startswith(REPLAY_STREAM_PREFIX) and name not in live
        ]
        return sum([await self._cleanup_stream(name) for name in orphans])

    async def sweep_once_connected(self) -> int | None:
        """The startup sweep: wait until NATS is connected, then sweep.

        On a whole-stack start NATS connects in the background after startup
        has begun, so a sweep run at once would find no connection and do
        nothing. This waits as long as it takes (the task is cancelled at
        shutdown), and logs once that it is still waiting when NATS has not
        connected within SWEEP_WAIT_NOTICE_SECONDS. None when no NATS is
        configured: then no replay stream can exist."""
        from .nats_client import nats_stats, wait_nats_connected

        if not await wait_nats_connected(SWEEP_WAIT_NOTICE_SECONDS):
            if nats_stats().get("state") == "not_configured":
                return None
            logger.warning(
                f"Replay stream sweep: NATS has not connected after "
                f"{SWEEP_WAIT_NOTICE_SECONDS:.0f} s; the sweep runs once it does"
            )
            if not await wait_nats_connected():
                return None
        return await self.sweep_orphan_streams()

    def get_session(self, session_id: str) -> dict | None:
        """Get replay session state."""
        session = self._sessions.get(session_id)
        if not session:
            return None
        return cast(dict[Any, Any] | None, session.model_dump(mode="json"))

    def list_sessions(self) -> list[dict]:
        """List all replay sessions."""
        return [s.model_dump(mode="json") for s in self._sessions.values()]

    async def pause(self, session_id: str) -> bool:
        """Pause a running replay."""
        from ..models.replay import ReplayStatus
        session = self._sessions.get(session_id)
        if not session or session.status != ReplayStatus.RUNNING:
            return False

        self._pause_flags[session_id].clear()  # Clear = paused
        session.status = ReplayStatus.PAUSED
        return True

    async def resume(self, session_id: str) -> bool:
        """Resume a paused replay."""
        from ..models.replay import ReplayStatus
        session = self._sessions.get(session_id)
        if not session or session.status != ReplayStatus.PAUSED:
            return False

        session.status = ReplayStatus.RUNNING
        self._pause_flags[session_id].set()  # Set = running
        return True

    async def cancel(self, session_id: str) -> bool:
        """Cancel a replay session and clean up NATS stream."""
        from ..models.replay import ReplayStatus
        session = self._sessions.get(session_id)
        if not session:
            return False

        if session.status in (ReplayStatus.RUNNING, ReplayStatus.PAUSED):
            # Unblock if paused
            if session_id in self._pause_flags:
                self._pause_flags[session_id].set()

            # Cancel the task
            task = self._tasks.get(session_id)
            if task and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        session.status = ReplayStatus.CANCELLED

        # Delete NATS stream
        await self._cleanup_stream(session.stream_name)

        return True

    async def _cleanup_stream(self, stream_name: str) -> bool:
        """Delete a replay NATS stream. True when NATS deleted it; a failure
        is logged and answers False, as does no NATS connection."""
        from .nats_client import get_jetstream
        js = get_jetstream()
        if not js:
            return False
        try:
            await js.delete_stream(stream_name)
        except Exception as e:
            logger.warning(f"Failed to delete stream {stream_name}: {e}")
            return False
        logger.info(f"Deleted replay stream {stream_name}")
        return True

    async def _publish_replay(self, session_id: str):
        """Background task that publishes replay events."""
        from ..models.document import Document
        from ..models.replay import ReplayStatus
        from .nats_client import get_jetstream
        _jetstream = get_jetstream()
        assert _jetstream is not None  # start() enforces NATS connected before launching this task

        session = self._sessions[session_id]
        session.status = ReplayStatus.RUNNING
        session.started_at = datetime.now(UTC)

        try:
            page = 1
            sequence = 0
            batch_size = session.batch_size

            while True:
                # Check pause flag
                await self._pause_flags[session_id].wait()

                # Fetch a batch of latest-version rows via the same shared
                # pipeline the precondition count ran — raw dicts, since an
                # aggregation does not return Document instances.
                skip = (page - 1) * batch_size
                # allowDiskUse: the per-document sort runs over whole rows and
                # would otherwise fail on a large namespace (100 MB limit).
                docs = await Document.get_motor_collection().aggregate(
                    self._latest_docs_pipeline(
                        session.filter, skip=skip, limit=batch_size
                    ),
                    allowDiskUse=True,
                ).to_list(None)

                if not docs:
                    break

                for doc_dict in docs:
                    # Check pause flag before each event
                    await self._pause_flags[session_id].wait()

                    sequence += 1
                    # Convert ObjectId and datetime to strings
                    doc_dict.pop("_id", None)
                    doc_dict.pop("id", None)

                    # Serialize dates
                    for key, val in doc_dict.items():
                        if isinstance(val, datetime):
                            doc_dict[key] = val.isoformat()

                    template_value = doc_dict.get("template_value", "unknown")
                    event = {
                        "event_type": "document.created",
                        "timestamp": datetime.now(UTC).isoformat(),
                        "changed_by": "replay",
                        "document": doc_dict,
                        "metadata": {
                            "replay": True,
                            "replay_session_id": session_id,
                            "sequence": sequence,
                            "total": session.total_count,
                        },
                    }

                    subject = f"{session.subject_prefix}.documents.{template_value}"
                    payload = json.dumps(event, default=str).encode()
                    await _jetstream.publish(subject, payload)

                    session.published = sequence

                    # Throttle
                    if session.throttle_ms > 0:
                        await asyncio.sleep(session.throttle_ms / 1000.0)

                page += 1

            # Publish completion event
            complete_event = {
                "event_type": "replay.complete",
                "timestamp": datetime.now(UTC).isoformat(),
                "session_id": session_id,
                "total_published": session.published,
            }
            await _jetstream.publish(
                f"{session.subject_prefix}.complete",
                json.dumps(complete_event).encode(),
            )

            session.status = ReplayStatus.COMPLETED
            session.completed_at = datetime.now(UTC)
            logger.info(f"Replay {session_id} completed: {session.published} events published")

        except asyncio.CancelledError:
            logger.info(f"Replay {session_id} cancelled at {session.published}/{session.total_count}")
            raise
        except Exception as e:
            session.status = ReplayStatus.FAILED
            session.error = str(e)
            logger.error(f"Replay {session_id} failed: {e}")


# Global instance
_replay_service: ReplayService | None = None


def get_replay_service() -> ReplayService:
    """Get or create the global replay service."""
    global _replay_service
    if _replay_service is None:
        _replay_service = ReplayService()
    return _replay_service
