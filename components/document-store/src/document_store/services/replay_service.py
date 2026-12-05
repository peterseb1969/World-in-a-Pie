"""Event replay service — replays stored documents as NATS events.

A replay stream (``WIP_REPLAY_<session>``, in NATS memory) has one owner per
delete, and the owners do not overlap:

* ``start_replay`` creates it;
* the replay task frees it when the run ends — completed, failed or cancelled.
  A subscriber takes replay events live on ``wip.replay.<session>.>`` and has
  no JetStream access to the stream, so past the end of a run the stream has no
  reader left, and keeping it would hold bytes for nobody;
* ``cancel`` frees it as well, for a run whose task never started and to retry a
  release NATS could not make; ``session.stream_released`` records that the
  stream is gone, so those two paths ask for one delete;
* the startup sweep frees every replay stream that no session in this process's
  memory owns — what an earlier run left, including a release that failed there.

The service's own shutdown deletes no stream. A delete NATS refused or did not
answer while this process ran waits for the next run's sweep, and the failed
release says so."""

import asyncio
import contextlib
import json
import logging
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, cast

logger = logging.getLogger(__name__)

# How long an unconsumed replay event stays in its NATS stream.
REPLAY_STREAM_MAX_AGE_SECONDS = 24 * 60 * 60
# Every stream this service owns carries this prefix; the startup sweep only
# ever deletes streams it starts.
REPLAY_STREAM_PREFIX = "WIP_REPLAY_"
# Finished sessions kept readable (status, error) before the oldest are forgotten.
KEEP_FINISHED_SESSIONS = 50
# How long the startup sweep waits for NATS before it logs that it is still
# waiting. Each wait asks for this long, so the notice follows the clock rather
# than the answer of a single wait (which a disconnect can cut short before the
# window has passed).
SWEEP_WAIT_NOTICE_SECONDS = 60.0
# How often the startup sweep starts over when NATS went away during a pass.
# A pass that ends because NATS would not answer could otherwise be started
# again the moment the connection check passes, without waiting for anything.
SWEEP_RECONNECT_RETRIES = 3
# How long the connection wait rests before checking again, so that a pass
# which did not suspend (see _await_connection) still yields the event loop.
SWEEP_WAIT_RETRY_SECONDS = 0.5


class StreamDeletion(StrEnum):
    """How NATS answered a request to delete a replay stream."""

    DELETED = "deleted"
    """NATS removed the stream."""
    ABSENT = "absent"
    """NATS holds no such stream: there is nothing left to delete."""
    REFUSED = "refused"
    """NATS answered and would not remove it."""
    UNREACHABLE = "unreachable"
    """There was no connection to ask, the request could not reach NATS, or
    NATS did not answer in time."""

    @property
    def gone(self) -> bool:
        """The stream is no longer in NATS, whether this request removed it or
        it was already missing."""
        return self in (StreamDeletion.DELETED, StreamDeletion.ABSENT)


@dataclass(frozen=True)
class SweepOutcome:
    """What the orphan sweep got done.

    ``deleted`` accumulates over the passes of one startup sweep: a rerun
    re-lists, so a stream an earlier pass deleted is not asked for twice, and
    the counts of the last pass describe what is still in NATS.
    """

    deleted: int = 0
    refused: int = 0
    not_tried: int = 0
    listing_complete: bool = True

    @property
    def clean(self) -> bool:
        """NATS answered every part of this sweep and nothing was left."""
        return self.refused == 0 and self.not_tried == 0 and self.listing_complete

    @property
    def interrupted(self) -> bool:
        """NATS did not answer the whole pass — it went away or did not answer
        in time before a delete, or the listing stopped early — so a rerun once
        it is back can still reach what is left. A delete NATS refused is not
        an interruption: asking again gets the same answer."""
        return self.not_tried > 0 or not self.listing_complete

    @property
    def problems(self) -> str:
        """What this sweep did not get done, as one clause; empty when it got
        all of it, so a caller never reads a bare low count as an empty run."""
        parts = []
        if self.refused:
            parts.append(f"{self.refused} delete(s) NATS refused")
        if self.not_tried:
            parts.append(
                f"{self.not_tried} stream(s) NATS did not delete before it went "
                f"away or did not answer in time"
            )
        if not self.listing_complete:
            parts.append("the stream listing did not finish, so NATS may hold more")
        return ", ".join(parts)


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


async def _sweepable_names(js: Any) -> tuple[list[str], bool]:
    """The stream names the startup sweep may act on, and whether the listing
    ran to the end. A page that fails is logged, and the names the earlier
    pages gave are kept: an outage partway still sweeps what NATS named. A
    listing that fails on its first page names nothing."""
    names, error = await _stream_names(js)
    if error is None:
        return names, True
    if not names:
        logger.warning(f"Replay stream sweep could not list NATS streams: {error}")
        return [], False
    logger.warning(
        f"Replay stream sweep: the NATS stream listing stopped after "
        f"{len(names)} stream(s) ({error}); sweeping those"
    )
    return names, False


class ReplayService:
    """Manages replay sessions that publish stored documents as NATS events."""

    def __init__(self):
        self._sessions: dict[str, Any] = {}  # session_id -> ReplaySession
        self._tasks: dict[str, asyncio.Task] = {}
        self._pause_flags: dict[str, asyncio.Event] = {}  # cleared = paused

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
                    # Unconsumed replay events expire on their own: the backstop
                    # for a stream whose delete never went through (NATS was gone
                    # when its run ended), so its documents do not stay in NATS
                    # memory for the life of the install.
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

        Forgetting a session deletes nothing in NATS: the replay task released
        its stream when the run ended and cancel releases one it cancels, so
        what eviction can reach is only the session state, which is what it
        forgets. A stream whose delete NATS could not make during this run
        stays for the next run's startup sweep, logged by the release that
        failed."""
        from ..models.replay import ReplayStatus
        finished = [
            sid for sid, s in self._sessions.items()
            if s.status in (ReplayStatus.COMPLETED, ReplayStatus.CANCELLED, ReplayStatus.FAILED)
        ]
        for sid in finished[: max(0, len(finished) - KEEP_FINISHED_SESSIONS)]:
            self._sessions.pop(sid, None)
            self._tasks.pop(sid, None)
            self._pause_flags.pop(sid, None)

    async def _release_stream(self, session: Any) -> None:
        """Free a session's NATS stream, once.

        The replay task calls this when its run ends, and ``cancel`` calls it
        for a run whose task never started; whichever reaches NATS first makes
        the delete, and ``session.stream_released`` keeps the other from asking
        again. A delete NATS refused or did not answer leaves the flag unset,
        so a later cancel tries again and, failing that, the next run's startup
        sweep finds the stream."""
        if session.stream_released:
            return
        result = await self._delete_stream(session.stream_name)
        if result.gone:
            session.stream_released = True
        elif result is StreamDeletion.UNREACHABLE:
            logger.warning(
                f"Replay stream {session.stream_name} is still in NATS: the delete "
                f"never got an answer. It is retried by the next cancel of this "
                f"session, and by the startup sweep after a restart."
            )
        # A refusal is logged by _delete_stream, with NATS's reason.

    async def sweep_orphan_streams(self) -> SweepOutcome | None:
        """Delete replay streams left behind by an earlier run of this process.

        Session state lives only in memory: after a restart no session can be
        listed, resumed or cancelled, so every WIP_REPLAY_* stream NATS still
        holds belongs to nothing anyone can address. While this process runs, a
        stream whose session it still knows has an owner — the replay task frees
        it at the end of the run, or cancel does — so those are left alone,
        including a session started while the listing ran. That is why the live
        set is read after the listing.

        The return says what NATS did: how many streams it deleted, and what it
        refused or did not reach before it went away (``SweepOutcome``). None
        means there was no connection to ask: startup does not fail on it, and
        nothing reports "deleted 0" for a sweep that never looked. A listing
        that fails partway sweeps the names it gave and reports itself
        unfinished; both cases are logged.

        One process owns every replay stream: document-store runs as a single
        replica on every target, and the sessions live in its memory. A second
        replica would sweep the first one's live streams."""
        from .nats_client import get_jetstream

        js = get_jetstream()
        if js is None:
            return None
        names, listing_complete = await _sweepable_names(js)
        # Read after the listing: a session started while it ran has its
        # stream listed and must count as live.
        live = {session.stream_name for session in self._sessions.values()}
        orphans = [
            name for name in names
            if name and name.startswith(REPLAY_STREAM_PREFIX) and name not in live
        ]
        deleted_orphans = await self._delete_orphans(orphans)
        return replace(deleted_orphans, listing_complete=listing_complete)

    async def _delete_orphans(self, orphans: list[str]) -> SweepOutcome:
        """Delete the orphaned names in order and count how NATS answered each.
        A name NATS does not answer ends the pass: every name after it is
        untouched too, and that is what ``not_tried`` says."""
        deleted = refused = not_tried = 0
        for index, name in enumerate(orphans):
            result = await self._delete_stream(name)
            if result is StreamDeletion.DELETED:
                deleted += 1
            elif result is StreamDeletion.REFUSED:
                refused += 1
            elif result is StreamDeletion.UNREACHABLE:
                # NATS did not answer: every name after this one is untouched.
                not_tried = len(orphans) - index
                break
            # ABSENT: NATS holds it no longer — nothing deleted, nothing left.
        return SweepOutcome(deleted=deleted, refused=refused, not_tried=not_tried)

    async def _await_connection(self) -> bool:
        """Wait for a live NATS connection. False only when this service has no
        NATS configured, so no replay stream can exist to sweep.

        Logs once that the sweep is still waiting, and only once
        SWEEP_WAIT_NOTICE_SECONDS has actually passed: ``wait_connected``
        answers False as soon as a connection drops, even one that had been up,
        so its answer cannot mark the window — the clock does.

        A drop that has not yet reached the bus's disconnected callback leaves
        the connected event set, and waiting on a set event does not suspend, so
        that answer comes back at once. Every pass that keeps waiting therefore
        rests SWEEP_WAIT_RETRY_SECONDS, which is what yields the loop to the
        reconnect it is waiting for."""
        from .nats_client import get_jetstream, nats_stats, wait_nats_connected

        loop = asyncio.get_running_loop()
        notice_at = loop.time() + SWEEP_WAIT_NOTICE_SECONDS
        notified = False
        while get_jetstream() is None:
            if not await wait_nats_connected(SWEEP_WAIT_NOTICE_SECONDS):
                if nats_stats().get("state") == "not_configured":
                    return False
                if not notified and loop.time() >= notice_at:
                    notified = True
                    logger.warning(
                        f"Replay stream sweep: NATS has not connected after "
                        f"{SWEEP_WAIT_NOTICE_SECONDS:.0f} s; the sweep runs once it does"
                    )
                await asyncio.sleep(SWEEP_WAIT_RETRY_SECONDS)
        return True

    async def sweep_once_connected(self) -> SweepOutcome | None:
        """The startup sweep: wait until NATS is connected, then sweep, and run
        the sweep again if NATS did not answer the whole pass.

        On a whole-stack start NATS connects in the background after startup
        has begun, so a sweep run at once would find no connection and do
        nothing. This waits as long as it takes (the task is cancelled at
        shutdown). A pass NATS did not finish is retried once the connection is
        back — a rerun re-lists, so a stream an earlier pass deleted is not
        asked for twice — up to SWEEP_RECONNECT_RETRIES times: a NATS that
        passes the connection check and then will not answer deletes would
        otherwise restart the sweep forever.

        None is the answer only when no NATS is configured. Every other answer
        carries what was deleted and what was left, so a low count is never read
        as an empty earlier run."""
        if not await self._await_connection():
            return None
        deleted = 0
        outcome = SweepOutcome()
        retries = 0
        while True:
            swept = await self.sweep_orphan_streams()
            # None here means NATS went away between the connection check and
            # the sweep: this pass listed nothing.
            outcome = swept if swept is not None else SweepOutcome(listing_complete=False)
            deleted += outcome.deleted
            if not outcome.interrupted:
                break
            if retries >= SWEEP_RECONNECT_RETRIES:
                logger.warning(
                    f"Replay stream sweep: gave up after {retries} retry(ies); {outcome.problems}"
                )
                break
            retries += 1
            # INFO, not WARNING: the pass that failed already logged why, and a
            # sweep that finishes on a retry leaves nothing behind.
            logger.info(
                f"Replay stream sweep: {outcome.problems}; running the sweep again "
                f"once NATS answers (retry {retries} of {SWEEP_RECONNECT_RETRIES})"
            )
            if not await self._await_connection():
                break
        return replace(outcome, deleted=deleted)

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

        # Unblock if paused.
        if session_id in self._pause_flags:
            self._pause_flags[session_id].set()

        # Stop the run wherever it has got to, a task that has not started
        # included: one left running would keep publishing events for a session
        # its caller has cancelled.
        task = self._tasks.get(session_id)
        if task and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        session.status = ReplayStatus.CANCELLED

        # The task, if it ran, released the stream as its run ended. This covers
        # a task that never started, and retries a release NATS could not make.
        await self._release_stream(session)

        return True

    async def _delete_stream(self, stream_name: str) -> StreamDeletion:
        """Ask NATS to delete a replay stream, and report how it answered. A
        refusal and a delete NATS did not answer in time are logged here, each
        with its reason: whether an unanswered name matters is the caller's,
        which knows if it can try again."""
        from nats.errors import ConnectionClosedError
        from nats.js.errors import NotFoundError, ServiceUnavailableError

        from .nats_client import get_jetstream

        js = get_jetstream()
        if js is None:
            return StreamDeletion.UNREACHABLE
        try:
            await js.delete_stream(stream_name)
        except NotFoundError:
            return StreamDeletion.ABSENT
        except (ConnectionClosedError, ServiceUnavailableError):
            # The request never reached the server: nothing was refused, so the
            # name counts as not tried rather than failed.
            return StreamDeletion.UNREACHABLE
        except TimeoutError:
            # The builtin also catches nats-py's TimeoutError. NATS may or may
            # not have taken the delete: no answer in time is not a refusal,
            # so the name counts as not tried and a rerun can confirm it.
            logger.warning(
                f"Delete of stream {stream_name} timed out: NATS did not answer "
                f"in time"
            )
            return StreamDeletion.UNREACHABLE
        except Exception as e:
            logger.warning(f"Failed to delete stream {stream_name}: {e}")
            return StreamDeletion.REFUSED
        logger.info(f"Deleted replay stream {stream_name}")
        return StreamDeletion.DELETED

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
        finally:
            # Whatever ended the run, its stream ends with it: every event it
            # would carry was either published or given up on, and a subscriber
            # could never read the stream itself.
            await self._release_stream(session)


# Global instance
_replay_service: ReplayService | None = None


def get_replay_service() -> ReplayService:
    """Get or create the global replay service."""
    global _replay_service
    if _replay_service is None:
        _replay_service = ReplayService()
    return _replay_service
