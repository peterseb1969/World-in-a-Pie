"""Replay streams are freed when nothing can address them any more.

Provenance: CASE-1275 (8632edde R1, and the R4 low).

Cancel was the only path that deleted a replay stream. A session that completed
or failed kept its stream until its message age expired 24 hours later, and a
restart lost the session state entirely — so the streams of an earlier run
belonged to nothing anyone could list or cancel, and piled up by name.
Streams are now deleted when the session that owned them goes out of the API's
reach, and every replay stream left by a previous run is swept at startup.
Completion still keeps the stream, until its session is forgotten or its
messages age out; subscribers receive replay events live and cannot read it.

A NATS that cannot create the stream is reported as an outage (503 at the route),
not a bare 500.
"""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pytest_asyncio

from document_store.models.document import Document
from document_store.models.replay import ReplayFilter, ReplaySession, ReplayStatus
from document_store.services import nats_client
from document_store.services.replay_service import REPLAY_STREAM_PREFIX, ReplayService

NS = "replay1275"


@pytest_asyncio.fixture(autouse=True)
async def _init_beanie(session_mongo_client):
    from tests.conftest import _ensure_beanie

    await _ensure_beanie(session_mongo_client)
    await Document.delete_all()


class _FakeJetStream:
    def __init__(self, *, stream_names=(), fail_add_with: Exception | None = None):
        self.stream_names = list(stream_names)
        self.deleted: list[str] = []
        self.created: list = []
        self.fail_add_with = fail_add_with

    async def streams_info(self, offset=0):
        # nats-py's shape: a coroutine answering one page as a list. Pages of
        # two, so a sweep over more streams than one page must walk the offset.
        page = self.stream_names[offset:offset + 2]
        return [SimpleNamespace(config=SimpleNamespace(name=name)) for name in page]

    async def delete_stream(self, name):
        self.deleted.append(name)
        # NATS really drops the stream: a later listing no longer names it.
        if name in self.stream_names:
            self.stream_names.remove(name)

    async def add_stream(self, config):
        if self.fail_add_with is not None:
            raise self.fail_add_with
        self.created.append(config)

    async def publish(self, subject, payload):
        pass


def _nats(js: _FakeJetStream):
    return patch.object(nats_client, "get_jetstream", lambda: js)


class _DropsAfterNDeletes(_FakeJetStream):
    """A NATS that goes away after ``after`` deletes and stays away until
    ``up`` is set back (which the patched connection wait stands for)."""

    def __init__(self, stream_names, after: int = 1):
        super().__init__(stream_names=stream_names)
        self.after = after
        self.up = True

    async def delete_stream(self, name):
        await super().delete_stream(name)
        if len(self.deleted) >= self.after:
            self.up = False


def _session(session_id: str, status: ReplayStatus) -> ReplaySession:
    return ReplaySession(
        session_id=session_id, filter=ReplayFilter(namespace=NS),
        stream_name=f"{REPLAY_STREAM_PREFIX}{session_id.upper()}",
        subject_prefix=f"wip.replay.{session_id}", status=status,
    )


@pytest.mark.asyncio
async def test_the_startup_sweep_deletes_streams_no_session_owns():
    js = _FakeJetStream(stream_names=[
        f"{REPLAY_STREAM_PREFIX}OLD1", f"{REPLAY_STREAM_PREFIX}OLD2",
        "WIP_DOCUMENTS", "WIP_REPLAY_LIVE",
    ])
    service = ReplayService()
    service._sessions["live"] = _session("live", ReplayStatus.RUNNING)

    with _nats(js):
        outcome = await service.sweep_orphan_streams()

    assert (outcome.deleted, outcome.refused, outcome.not_tried) == (2, 0, 0)
    assert outcome.clean
    assert js.deleted == [f"{REPLAY_STREAM_PREFIX}OLD1", f"{REPLAY_STREAM_PREFIX}OLD2"]


@pytest.mark.asyncio
async def test_the_sweep_reports_nothing_when_there_is_no_connection_to_ask():
    with patch.object(nats_client, "get_jetstream", lambda: None):
        assert await ReplayService().sweep_orphan_streams() is None


@pytest.mark.asyncio
async def test_a_listing_that_fails_at_once_reports_itself_unfinished():
    """A sweep that could not list must not read as "deleted 0, all clear": it
    reports the listing as unfinished, and that is what the startup line adds
    to its count."""
    class Broken(_FakeJetStream):
        async def streams_info(self, offset=0):
            raise RuntimeError("nats down")

    service = ReplayService()
    with _nats(Broken()):
        outcome = await service.sweep_orphan_streams()

    assert outcome.deleted == 0
    assert not outcome.listing_complete
    assert not outcome.clean
    assert outcome.problems


@pytest.mark.asyncio
async def test_a_forgetting_eviction_frees_the_streams_it_orphans(monkeypatch):
    import document_store.services.replay_service as mod

    monkeypatch.setattr(mod, "KEEP_FINISHED_SESSIONS", 1)
    service = ReplayService()
    for i, status in enumerate([ReplayStatus.COMPLETED, ReplayStatus.FAILED, ReplayStatus.RUNNING]):
        service._sessions[f"s{i}"] = _session(f"s{i}", status)
    js = _FakeJetStream()

    with _nats(js):
        service._evict_finished()
        await asyncio.sleep(0)  # let the scheduled delete run

    # s0 and s1 finished; only the newest stays readable, so s0's stream —
    # unreachable now that its session is gone — is freed with it.
    assert js.deleted == [f"{REPLAY_STREAM_PREFIX}S0"]
    assert "s0" not in service._sessions and "s1" in service._sessions


@pytest.mark.asyncio
async def test_a_stream_nats_cannot_create_is_an_outage_not_a_bare_500(monkeypatch):
    js = _FakeJetStream(fail_add_with=RuntimeError("nats: stream creation failed"))
    await Document(
        namespace=NS, document_id="d1", template_id="T", template_version=1,
        template_value="PROBE", identity_hash="h1", version=1, data={}, status="active",
    ).insert()

    with _nats(js), pytest.raises(RuntimeError, match="could not create the replay stream"):
        await ReplayService().start_replay({"namespace": NS}, throttle_ms=0)


@pytest.mark.asyncio
async def test_the_startup_sweep_waits_for_nats_to_connect():
    """On a whole-stack start NATS connects after startup: the sweep ran once,
    found no connection and did nothing, so an earlier run's streams stayed
    for their whole age-out window (772379ab review R1). It now waits."""
    js = _FakeJetStream(stream_names=[f"{REPLAY_STREAM_PREFIX}OLD1"])
    connected = asyncio.Event()

    async def wait_connected(timeout=None):
        await connected.wait()
        return True

    service = ReplayService()
    with patch.object(nats_client, "wait_nats_connected", wait_connected), \
            patch.object(nats_client, "get_jetstream", lambda: js if connected.is_set() else None):
        task = asyncio.create_task(service.sweep_once_connected())
        await asyncio.sleep(0.05)
        assert not task.done(), "the sweep gave up before NATS connected"
        connected.set()
        assert (await asyncio.wait_for(task, 1)).deleted == 1
    assert js.deleted == [f"{REPLAY_STREAM_PREFIX}OLD1"]


@pytest.mark.asyncio
async def test_without_nats_the_startup_sweep_does_nothing():
    async def not_configured(timeout=None):
        return False

    with patch.object(nats_client, "wait_nats_connected", not_configured), \
            patch.object(nats_client, "nats_stats", lambda: {"state": "not_configured"}):
        assert await ReplayService().sweep_once_connected() is None


@pytest.mark.asyncio
async def test_a_session_started_during_the_listing_keeps_its_stream():
    """772379ab R2: the live set was read before the listing, so a session
    started while the listing ran had its stream listed but not counted as
    live, and the sweep deleted it."""
    late = _session("late", ReplayStatus.RUNNING)
    service = ReplayService()

    class StartsMidListing(_FakeJetStream):
        async def streams_info(self, offset=0):
            if offset == 0:
                # The session starts, and its stream appears, between pages.
                service._sessions["late"] = late
                self.stream_names.append(late.stream_name)
            return await super().streams_info(offset)

    js = StartsMidListing(stream_names=[f"{REPLAY_STREAM_PREFIX}OLD1", "WIP_DOCUMENTS"])
    with _nats(js):
        assert (await service.sweep_orphan_streams()).deleted == 1
    assert js.deleted == [f"{REPLAY_STREAM_PREFIX}OLD1"]


@pytest.mark.asyncio
async def test_a_listing_that_fails_partway_sweeps_the_names_it_gave():
    """772379ab R6: a failed page threw away every name already listed."""
    class FailsOnSecondPage(_FakeJetStream):
        async def streams_info(self, offset=0):
            if offset > 0:
                raise RuntimeError("nats: timeout")
            return await super().streams_info(offset)

    js = FailsOnSecondPage(stream_names=[
        f"{REPLAY_STREAM_PREFIX}OLD1", "WIP_DOCUMENTS", f"{REPLAY_STREAM_PREFIX}OLD2",
    ])
    with _nats(js):
        outcome = await ReplayService().sweep_orphan_streams()
    # OLD2 was on the page that failed: left for the retry or the age-out, and
    # the outcome says the listing did not finish rather than claiming a count.
    assert js.deleted == [f"{REPLAY_STREAM_PREFIX}OLD1"]
    assert outcome.deleted == 1
    assert not outcome.listing_complete
    assert outcome.interrupted


@pytest.mark.asyncio
async def test_the_sweep_counts_only_the_deletes_nats_made():
    """d8fa5c79 R3: the count was every orphan attempted, failures included."""
    class RefusesOne(_FakeJetStream):
        async def delete_stream(self, name):
            if name.endswith("OLD2"):
                raise RuntimeError("nats: permissions violation")
            await super().delete_stream(name)

    js = RefusesOne(stream_names=[f"{REPLAY_STREAM_PREFIX}OLD1", f"{REPLAY_STREAM_PREFIX}OLD2"])
    with _nats(js):
        outcome = await ReplayService().sweep_orphan_streams()
    assert js.deleted == [f"{REPLAY_STREAM_PREFIX}OLD1"]
    assert (outcome.deleted, outcome.refused, outcome.not_tried) == (1, 1, 0)
    # A refusal is NATS answering "no": the sweep does not retry it forever.
    assert not outcome.clean and not outcome.interrupted


@pytest.mark.asyncio
async def test_a_sweep_still_waiting_for_nats_says_so_once(monkeypatch, caplog):
    """d8fa5c79 R4: a NATS that never connected left the sweep waiting with
    nothing logged. The notice fires once the wait has actually run its length,
    and only once; the sweep keeps waiting after it."""
    import document_store.services.replay_service as mod

    monkeypatch.setattr(mod, "SWEEP_WAIT_NOTICE_SECONDS", 0.02)
    connected = asyncio.Event()
    waits: list[float | None] = []

    async def wait_connected(timeout=None):
        waits.append(timeout)
        await asyncio.sleep(timeout or 0)
        return connected.is_set()

    js = _FakeJetStream()
    with patch.object(nats_client, "wait_nats_connected", wait_connected), \
            patch.object(nats_client, "nats_stats", lambda: {"state": "connecting"}), \
            patch.object(nats_client, "get_jetstream", lambda: js if connected.is_set() else None):
        task = asyncio.create_task(ReplayService().sweep_once_connected())
        await asyncio.sleep(0.15)
        assert not task.done()
        assert caplog.text.count("has not connected") == 1
        connected.set()
        assert (await asyncio.wait_for(task, 1)).deleted == 0
    assert waits and all(w == 0.02 for w in waits)


@pytest.mark.asyncio
async def test_the_notice_does_not_claim_a_window_that_did_not_pass(monkeypatch, caplog):
    """f7a89341 R2: wait_connected answers False the moment a connection drops,
    even one that had been up. The sweep read that as the notice window having
    passed, and logged a wait of SWEEP_WAIT_NOTICE_SECONDS that had not
    happened. The notice now follows the clock."""
    import document_store.services.replay_service as mod

    monkeypatch.setattr(mod, "SWEEP_WAIT_NOTICE_SECONDS", 0.5)
    connected = asyncio.Event()

    async def raced_wait(timeout=None):
        # The disconnect lands right after the connect is reported: the answer
        # comes back in milliseconds, whatever the window was.
        await asyncio.sleep(0.01)
        return False

    js = _FakeJetStream(stream_names=[f"{REPLAY_STREAM_PREFIX}OLD1"])
    with patch.object(nats_client, "wait_nats_connected", raced_wait), \
            patch.object(nats_client, "nats_stats", lambda: {"state": "reconnecting"}), \
            patch.object(nats_client, "get_jetstream", lambda: js if connected.is_set() else None):
        task = asyncio.create_task(ReplayService().sweep_once_connected())
        await asyncio.sleep(0.2)
        assert not task.done(), "the sweep left the wait at the first false answer"
        assert "has not connected" not in caplog.text
        connected.set()
        assert (await asyncio.wait_for(task, 1)).deleted == 1


@pytest.mark.asyncio
async def test_a_nats_that_goes_away_mid_sweep_reports_what_it_left():
    """f7a89341 R3: the deletes after the drop were skipped without a word, and
    the count read as the whole of the sweep."""
    js = _DropsAfterNDeletes([f"{REPLAY_STREAM_PREFIX}OLD{i}" for i in (1, 2, 3)])
    with patch.object(nats_client, "get_jetstream", lambda: js if js.up else None):
        outcome = await ReplayService().sweep_orphan_streams()

    assert js.deleted == [f"{REPLAY_STREAM_PREFIX}OLD1"]
    assert (outcome.deleted, outcome.not_tried) == (1, 2)
    assert not outcome.clean and outcome.interrupted
    assert outcome.problems


@pytest.mark.asyncio
async def test_a_sweep_interrupted_by_nats_runs_again_once_it_is_back(caplog):
    """Across a reconnect the rest is swept, and the count is the whole of it:
    a rerun re-lists, so a stream an earlier pass deleted is not asked for
    twice."""
    js = _DropsAfterNDeletes([f"{REPLAY_STREAM_PREFIX}OLD{i}" for i in (1, 2, 3)])

    async def reconnecting_wait(timeout=None):
        # The wait stands for the reconnect itself: it ends with NATS back.
        js.up = True
        return True

    with patch.object(nats_client, "wait_nats_connected", reconnecting_wait), \
            patch.object(nats_client, "get_jetstream", lambda: js if js.up else None):
        outcome = await ReplayService().sweep_once_connected()

    assert js.deleted == [f"{REPLAY_STREAM_PREFIX}OLD{i}" for i in (1, 2, 3)]
    assert outcome.deleted == 3 and outcome.clean
    assert any(r.levelno >= logging.WARNING for r in caplog.records), "the interrupted pass went unreported"


@pytest.mark.asyncio
async def test_a_nats_that_keeps_going_away_is_not_swept_after_forever(caplog):
    """A reconnect that does not hold must end in a reported partial sweep, not
    in the sweep restarting without end."""
    js = _DropsAfterNDeletes([f"{REPLAY_STREAM_PREFIX}OLD{i}" for i in (1, 2, 3, 4, 5)])

    async def reconnecting_wait(timeout=None):
        js.up = True
        return True

    with patch.object(nats_client, "wait_nats_connected", reconnecting_wait), \
            patch.object(nats_client, "get_jetstream", lambda: js if js.up else None):
        outcome = await ReplayService().sweep_once_connected()

    assert len(js.deleted) == 4
    assert (outcome.deleted, outcome.not_tried) == (4, 1)
    assert not outcome.clean
    assert any(r.levelno >= logging.WARNING for r in caplog.records)


@pytest.mark.asyncio
async def test_without_nats_configured_the_sweep_logs_nothing(caplog):
    async def not_configured(timeout=None):
        return False

    with patch.object(nats_client, "wait_nats_connected", not_configured), \
            patch.object(nats_client, "nats_stats", lambda: {"state": "not_configured"}):
        assert await ReplayService().sweep_once_connected() is None
    assert "Replay stream sweep" not in caplog.text


@pytest.mark.asyncio
async def test_evicting_a_cancelled_session_does_not_delete_its_stream_again(monkeypatch):
    """6cf5ffb4 R2: cancel deletes the stream; eviction deleted it a second
    time, and NATS's not-found answer was logged as a failed delete."""
    import document_store.services.replay_service as mod

    monkeypatch.setattr(mod, "KEEP_FINISHED_SESSIONS", 0)
    service = ReplayService()
    service._sessions["c"] = _session("c", ReplayStatus.CANCELLED)
    service._sessions["f"] = _session("f", ReplayStatus.FAILED)
    js = _FakeJetStream()

    with _nats(js):
        service._evict_finished()
        await asyncio.sleep(0)

    assert js.deleted == [f"{REPLAY_STREAM_PREFIX}F"]
    assert not service._sessions

