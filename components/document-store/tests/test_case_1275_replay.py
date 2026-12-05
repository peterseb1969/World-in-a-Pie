"""Replay streams: one owner per delete, and a sweep that reports what it missed.

Provenance: CASE-1275 (8632edde R1, and the R4 low), CASE-1559 over the
forward review of CASE-1520's fix (f7a89341 R1, R2, R3), and CASE-1586 (the
sweep reruns a delete NATS did not answer in time).

Cancel was once the only path that deleted a replay stream, and a restart lost
the session state, so the streams of an earlier run belonged to nothing anyone
could list or cancel and piled up by name. The run owns its stream now: the
replay task releases it when the run ends — completed, failed or cancelled —
cancel releases one whose task never started, and the flag on the session makes
those two asks one delete. Eviction forgets session state and touches no stream.
Every replay stream no live session owns is deleted by the startup sweep, which
reports the deletes NATS refused or did not reach instead of leaving a low count
standing alone, and runs again after a reconnect that cut a pass short, or a
delete NATS did not answer in time.

A NATS that cannot create the stream is reported as an outage (503 at the route),
not a bare 500.
"""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pytest_asyncio
from nats.js.errors import NotFoundError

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


class _NoYieldWait:
    """Stands for ``wait_nats_connected`` when a drop has not yet reached the
    bus's disconnected callback: the connected event is still set, so waiting on
    it answers False and never suspends the caller. Nothing here awaits — that
    is the point. ``passes`` counts its own calls so a caller that loops on this
    answer without resting is reported, instead of freezing the suite."""

    def __init__(self, limit: int = 20):
        self.passes = 0
        self.limit = limit

    async def __call__(self, timeout: float | None = None) -> bool:
        self.passes += 1
        assert self.passes <= self.limit, (
            f"the connection wait ran {self.passes} passes without suspending: it is "
            "spinning, and the reconnect it is waiting for cannot run"
        )
        return False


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
async def test_forgetting_a_session_touches_no_stream(monkeypatch):
    """CASE-1559: eviction read the status to guess whether a stream still
    needed deleting, making it a second owner of streams the run owns. It
    forgets session state only now."""
    import document_store.services.replay_service as mod

    monkeypatch.setattr(mod, "KEEP_FINISHED_SESSIONS", 1)
    service = ReplayService()
    for i, status in enumerate([ReplayStatus.COMPLETED, ReplayStatus.FAILED, ReplayStatus.RUNNING]):
        service._sessions[f"s{i}"] = _session(f"s{i}", status)
    js = _FakeJetStream()

    with _nats(js):
        service._evict_finished()

    # s0 and s1 finished; only the newest stays readable, and neither stream is
    # deleted on the way out.
    assert js.deleted == []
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
async def test_the_wait_for_a_dropped_connection_lets_the_reconnect_run(monkeypatch):
    """A NATS that drops before its disconnected callback runs is already
    unreachable while the bus's connected event stays set, so the connection
    wait answers False without suspending anyone. A wait loop that re-reads the
    connection on that answer never yields: the reconnect that would end the wait
    cannot run, and the process sits at 100% CPU with every request stalled. Each
    pass rests, so the wait yields."""
    import document_store.services.replay_service as mod

    monkeypatch.setattr(mod, "SWEEP_WAIT_RETRY_SECONDS", 0.01)
    js = _FakeJetStream(stream_names=[f"{REPLAY_STREAM_PREFIX}OLD1"])
    back = asyncio.Event()
    waiter = _NoYieldWait()

    async def reconnect_soon():
        await asyncio.sleep(0.05)
        back.set()

    with patch.object(nats_client, "wait_nats_connected", waiter), \
            patch.object(nats_client, "nats_stats", lambda: {"state": "reconnecting"}), \
            patch.object(nats_client, "get_jetstream", lambda: js if back.is_set() else None):
        reconnector = asyncio.create_task(reconnect_soon())
        outcome = await asyncio.wait_for(ReplayService().sweep_once_connected(), 2)

    assert reconnector.done(), "the sweep never gave the loop to the task that reconnects"
    assert outcome.deleted == 1


@pytest.mark.asyncio
async def test_the_wait_after_a_mid_sweep_drop_lets_the_reconnect_run(monkeypatch):
    """The same wait at the retry site: a delete that finds NATS gone ends the
    pass, and the sweep then waits for the reconnect before starting over."""
    import document_store.services.replay_service as mod

    monkeypatch.setattr(mod, "SWEEP_WAIT_RETRY_SECONDS", 0.01)
    # Goes away after the second delete; the third is the one it does not reach.
    js = _DropsAfterNDeletes([f"{REPLAY_STREAM_PREFIX}OLD{i}" for i in (1, 2, 3)], after=2)
    waiter = _NoYieldWait()

    async def reconnect_soon():
        await asyncio.sleep(0.05)
        js.up = True

    with patch.object(nats_client, "wait_nats_connected", waiter), \
            patch.object(nats_client, "nats_stats", lambda: {"state": "reconnecting"}), \
            patch.object(nats_client, "get_jetstream", lambda: js if js.up else None):
        reconnector = asyncio.create_task(reconnect_soon())
        outcome = await asyncio.wait_for(ReplayService().sweep_once_connected(), 2)

    assert reconnector.done(), "the sweep never gave the loop to the task that reconnects"
    assert js.deleted == [f"{REPLAY_STREAM_PREFIX}OLD{i}" for i in (1, 2, 3)]
    assert outcome.deleted == 3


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
async def test_a_sweep_interrupted_by_nats_runs_again_once_it_is_back():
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


@pytest.mark.asyncio
async def test_a_delete_that_times_out_is_swept_again(caplog):
    """CASE-1586: a delete NATS did not answer in time was counted as a
    refusal, and a refusal is not an interruption, so the startup sweep ended
    without rerunning the pass and the stream stayed."""
    import nats.errors

    class TimesOutOnce(_FakeJetStream):
        def __init__(self, stream_names):
            super().__init__(stream_names=stream_names)
            self.answered = False

        async def delete_stream(self, name):
            if not self.answered:
                self.answered = True
                raise nats.errors.TimeoutError()
            await super().delete_stream(name)

    js = TimesOutOnce([f"{REPLAY_STREAM_PREFIX}OLD1"])

    async def connected_at_once(timeout=None):
        return True

    with patch.object(nats_client, "wait_nats_connected", connected_at_once), \
            patch.object(nats_client, "get_jetstream", lambda: js):
        outcome = await ReplayService().sweep_once_connected()

    assert js.deleted == [f"{REPLAY_STREAM_PREFIX}OLD1"]
    assert outcome.deleted == 1 and outcome.clean
    # The timed-out delete is logged, with the stream named.
    assert any(
        r.levelno >= logging.WARNING and REPLAY_STREAM_PREFIX in r.getMessage()
        for r in caplog.records
    )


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


async def _seed(n: int = 1) -> None:
    """Active documents in NS, enough for a replay run to publish."""
    for i in range(n):
        await Document(
            namespace=NS, document_id=f"c1559-{i}", template_id="T-1559",
            template_version=1, template_value="PROBE", identity_hash=f"h1559-{i}",
            version=1, data={"i": i}, status="active",
        ).insert()


@pytest.mark.asyncio
async def test_a_completed_replay_releases_its_own_stream():
    """CASE-1559: the run frees its stream, rather than holding published
    documents in NATS memory for a subscriber that cannot read it."""
    js = _FakeJetStream()
    await _seed()
    service = ReplayService()

    with _nats(js):
        session = await service.start_replay({"namespace": NS}, throttle_ms=0)
        sid = session["session_id"]
        await asyncio.wait_for(service._tasks[sid], 10)

    assert service.get_session(sid)["status"] == "completed"
    assert js.deleted == [session["stream_name"]]
    assert service._sessions[sid].stream_released is True


@pytest.mark.asyncio
async def test_a_failed_replay_releases_its_own_stream():
    """A run that died midway is the one still holding its stream: no later
    path of this process would free it."""
    class PublishFails(_FakeJetStream):
        async def publish(self, subject, payload):
            raise RuntimeError("nats: no route to stream")

    js = PublishFails()
    await _seed()
    service = ReplayService()

    with _nats(js):
        session = await service.start_replay({"namespace": NS}, throttle_ms=0)
        sid = session["session_id"]
        await asyncio.wait_for(service._tasks[sid], 10)

    assert service.get_session(sid)["status"] == "failed"
    assert js.deleted == [session["stream_name"]]


@pytest.mark.asyncio
async def test_a_cancel_of_a_running_replay_deletes_its_stream_once():
    """The task frees the stream as it is cancelled and cancel frees it too:
    the flag makes that one ask, with no second one to come back not-found."""
    js = _FakeJetStream()
    await _seed(3)
    service = ReplayService()

    with _nats(js):
        session = await service.start_replay({"namespace": NS}, throttle_ms=50)
        sid = session["session_id"]
        await asyncio.sleep(0.06)  # midway through the publish
        assert await service.cancel(sid) is True

    assert service._sessions[sid].stream_released is True
    assert js.deleted == [session["stream_name"]]


@pytest.mark.asyncio
async def test_a_cancel_of_a_run_that_never_started_releases_the_stream():
    """A task cancelled before it ran has no ending to release from, so cancel
    is the owner for that run."""
    service = ReplayService()
    service._sessions["p"] = _session("p", ReplayStatus.PENDING)
    task = asyncio.create_task(asyncio.sleep(999))
    service._tasks["p"] = task
    js = _FakeJetStream()

    with _nats(js):
        assert await service.cancel("p") is True

    assert task.cancelled()
    assert js.deleted == [f"{REPLAY_STREAM_PREFIX}P"]


@pytest.mark.asyncio
async def test_cancelling_twice_deletes_the_stream_once():
    service = ReplayService()
    service._sessions["c"] = _session("c", ReplayStatus.RUNNING)
    pause = asyncio.Event()
    pause.set()
    service._pause_flags["c"] = pause
    js = _FakeJetStream()

    with _nats(js):
        assert await service.cancel("c") is True
        assert await service.cancel("c") is True

    assert js.deleted == [f"{REPLAY_STREAM_PREFIX}C"]


@pytest.mark.asyncio
async def test_a_cancel_whose_delete_failed_is_retried_by_the_next():
    """f7a89341 R1: eviction skipped a CANCELLED session's stream on the
    assumption that the cancel had deleted it, so a delete NATS could not make
    left the stream in place for good."""
    service = ReplayService()
    session = _session("c", ReplayStatus.RUNNING)
    service._sessions["c"] = session
    pause = asyncio.Event()
    pause.set()
    service._pause_flags["c"] = pause
    js = _FakeJetStream()

    with patch.object(nats_client, "get_jetstream", lambda: None):
        assert await service.cancel("c") is True
    assert js.deleted == [] and session.stream_released is False

    with _nats(js):
        assert await service.cancel("c") is True

    assert js.deleted == [f"{REPLAY_STREAM_PREFIX}C"]
    assert session.stream_released is True


@pytest.mark.asyncio
async def test_a_stream_nats_says_is_already_gone_is_not_a_failed_delete(caplog):
    """A delete that comes back not-found used to leave a warning that read as
    a broken delete; it now counts as released, so no later path asks again."""
    class AnswersGone(_FakeJetStream):
        async def delete_stream(self, name):
            raise NotFoundError(err_code=10059, description="stream not found")

    service = ReplayService()
    session = _session("g", ReplayStatus.RUNNING)
    service._sessions["g"] = session

    with _nats(AnswersGone()):
        await service._release_stream(session)

    assert session.stream_released is True
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

