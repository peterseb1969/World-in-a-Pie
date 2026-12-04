"""The lock names the deletion that holds it.

Whether a locked namespace record was the deletion's own was inferred: any
locked record with the prefix stood, and one carrying the namespace id the
journal recorded was taken for the deletion's own lock — which an
ID-preserving restore reproduces. The unlock had the same weakness: whichever
run reached the record last gave it back, including a run that had just lost
its journal to another run. Ownership is now written down: taking the lock
stamps the journal's id on the record, the unlock is conditional on that
stamp, and a run that lost its claim leaves the lock to the run that holds the
journal. A lock stamped before stamps existed still falls back to the
namespace id, the only evidence it carries.

Also here: a key-batch drop that fails no longer costs the unlock it followed,
a DELETE refused because another deletion got the lock first still answers the
409 or 404 it earned when its own journal cannot be discarded, and a run that
stops with its journal open re-arms the recovery loop instead of waiting for a
restart.

Provenance: CASE-1421.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from bson import ObjectId
from pymongo.errors import OperationFailure

import registry.services.namespace_deletion as mod
from registry.models.deletion_journal import DeletionJournal, DeletionStep
from registry.models.namespace import Namespace
from registry.services.namespace_deletion import (
    DeletionNotStarted,
    NamespaceDeletionService,
)
from tests.test_case_1283_registry_review import _entries, _entry_in

NS = "/api/registry/namespaces"


def _svc(monkeypatch) -> NamespaceDeletionService:
    svc = NamespaceDeletionService()
    monkeypatch.setattr(svc, "start_recovery", lambda: None)
    return svc


async def _namespace(client, headers) -> Namespace:
    prefix = f"own-{uuid.uuid4().hex[:8]}"
    r = await client.put(f"{NS}/{prefix}", json={"deletion_mode": "full"}, headers=headers)
    assert r.status_code == 200, r.text
    ns = await Namespace.find_one({"prefix": prefix})
    assert ns is not None
    return ns


async def _lock_under(prefix: str, namespace_id: str, stamp: str | None) -> None:
    """A namespace record locked for a deletion, as the store holds it. A
    ``stamp`` of None leaves the field absent."""
    fields: dict = {"status": "locked"}
    if stamp is not None:
        fields["deletion_journal_id"] = stamp
    await Namespace.get_motor_collection().update_one({"prefix": prefix}, {"$set": fields})


async def _journal_with_steps(prefix: str, namespace_id: str) -> DeletionJournal:
    """A journal whose run died with its steps stored and its claim given up:
    what the recovery loop picks up."""
    journal = DeletionJournal(
        namespace=prefix,
        namespace_id=namespace_id,
        status="in_progress",
        steps=[
            DeletionStep(order=1, store="mongodb", collection="registry_entries",
                        filter={"namespace": prefix}),
            DeletionStep(order=2, store="mongodb", collection="namespaces",
                        filter={"prefix": prefix}),
        ],
    )
    await journal.insert()
    return journal


@pytest.mark.asyncio
async def test_the_lock_names_the_journal_that_took_it(client, auth_headers, monkeypatch):
    ns = await _namespace(client, auth_headers)
    svc = _svc(monkeypatch)
    seen: list[str | None] = []
    real = svc._exec_mongodb_step

    async def look_then_run(step):
        live = await Namespace.find_one({"prefix": ns.prefix})
        seen.append(live.deletion_journal_id if live else None)
        return await real(step)

    monkeypatch.setattr(svc, "_exec_mongodb_step", look_then_run)
    journal = await svc.start_deletion(ns.prefix, requested_by="t")

    assert journal.status == "completed"
    assert seen and set(seen) == {str(journal.id)}, seen
    assert await Namespace.find_one({"prefix": ns.prefix}) is None


@pytest.mark.asyncio
async def test_a_step_keeps_a_namespace_another_deletion_locked(
    client, auth_headers, monkeypatch,
):
    """The recovery loop has no up-front live check: the step check is the one
    that decides. A record locked under the name by another journal is not this
    deletion's own, whatever its namespace_id — the same id an ID-preserving
    restore gives back."""
    ns = await _namespace(client, auth_headers)
    foreign = str(ObjectId())
    await _lock_under(ns.prefix, ns.namespace_id, foreign)
    await _entry_in(ns.prefix)
    journal = await _journal_with_steps(ns.prefix, ns.namespace_id)
    svc = _svc(monkeypatch)

    assert await svc.recover_incomplete_deletions() == 0

    kept = await Namespace.find_one({"prefix": ns.prefix})
    assert kept is not None and kept.status == "locked" and kept.deletion_journal_id == foreign
    assert await _entries(ns.prefix) == 1
    stored = await DeletionJournal.get(journal.id)
    assert stored is not None and stored.status == "completed_with_warnings", stored
    assert all(s.status == "completed_with_errors" and "exists again" in (s.error or "")
               for s in stored.steps), stored.steps


@pytest.mark.asyncio
async def test_a_resume_refuses_a_lock_another_deletion_stamped(client, auth_headers):
    ns = await _namespace(client, auth_headers)
    foreign = str(ObjectId())
    await _lock_under(ns.prefix, ns.namespace_id, foreign)
    await _entry_in(ns.prefix)
    await DeletionJournal(
        namespace=ns.prefix, namespace_id=ns.namespace_id, status="failed",
        steps=[DeletionStep(order=1, store="mongodb", collection="registry_entries",
                            filter={"namespace": ns.prefix})],
    ).insert()

    r = await client.post(f"{NS}/{ns.prefix}/resume-delete", headers=auth_headers)

    assert r.status_code == 409, r.text
    assert "another deletion" in r.json()["detail"]
    assert await _entries(ns.prefix) == 1
    assert (await Namespace.find_one({"prefix": ns.prefix})).deletion_journal_id == foreign


@pytest.mark.asyncio
async def test_a_run_that_loses_its_journal_leaves_the_lock_to_the_run_that_holds_it(
    client, auth_headers, monkeypatch,
):
    """The steps-store failed because another run took the journal over. The
    deletion is alive in that run, so this one gives nothing back: unlocking
    here would leave a namespace being deleted reading as usable."""
    ns = await _namespace(client, auth_headers)
    svc = _svc(monkeypatch)

    async def claim_lost(*_a, **_k):
        raise mod._ClaimLost("taken over by another run")

    monkeypatch.setattr(mod, "_write_journal", claim_lost)
    with pytest.raises(mod._ClaimLost):
        await svc.start_deletion(ns.prefix, requested_by="t")

    held = await Namespace.find_one({"prefix": ns.prefix})
    assert held is not None and held.status == "locked"
    left = await DeletionJournal.find_one({"namespace": ns.prefix})
    assert left is not None and left.building and held.deletion_journal_id == str(left.id)


@pytest.mark.asyncio
async def test_a_batch_drop_that_fails_does_not_cost_the_unlock(
    client, auth_headers, monkeypatch,
):
    ns = await _namespace(client, auth_headers)
    svc = _svc(monkeypatch)

    async def fail_store(*_a, **_k):
        raise OperationFailure("not primary", code=10107)

    async def fail_drop(*_a, **_k):
        raise OperationFailure("not primary", code=10107)

    monkeypatch.setattr(mod, "_write_journal", fail_store)
    monkeypatch.setattr(mod, "_drop_batches", fail_drop)
    with pytest.raises(DeletionNotStarted, match="is active again"):
        await svc.start_deletion(ns.prefix, requested_by="t")

    freed = await Namespace.find_one({"prefix": ns.prefix})
    assert freed.status == "active" and freed.deletion_journal_id is None
    assert await DeletionJournal.find_one({"namespace": ns.prefix}) is None


@pytest.mark.asyncio
async def test_a_run_that_leaves_its_journal_open_re_arms_recovery(
    client, auth_headers, monkeypatch,
):
    """The loop retires once a pass finds nothing, and a request's run does not
    arm it: a journal left open by a run in a live process waited for a
    restart."""
    ns = await _namespace(client, auth_headers)
    await _journal_with_steps(ns.prefix, ns.namespace_id)
    svc = NamespaceDeletionService()
    armed: list[int] = []
    monkeypatch.setattr(svc, "start_recovery", lambda: armed.append(1))

    async def stop_midway(*_a, **_k):
        raise RuntimeError("the run stopped")

    monkeypatch.setattr(svc, "_run_steps", stop_midway)
    assert await svc.recover_incomplete_deletions() == 1
    assert armed == [1]


@pytest.mark.asyncio
async def test_a_deletion_that_finished_does_not_re_open_the_loop(
    client, auth_headers, monkeypatch,
):
    ns = await _namespace(client, auth_headers)
    svc = NamespaceDeletionService()
    armed: list[int] = []
    monkeypatch.setattr(svc, "start_recovery", lambda: armed.append(1))

    journal = await svc.start_deletion(ns.prefix, requested_by="t")

    assert journal.status == "completed"
    assert armed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["locked", "gone"])
async def test_a_refused_delete_answers_its_own_status_when_its_journal_sticks(
    client, auth_headers, monkeypatch, answer,
):
    """The other deletion answered 409 (or the name went away: 404). Discarding
    the journal this request will not use is cleanup: it may not turn the
    refusal into a 500, and the journal it cannot remove is the recovery loop's
    to discard."""
    ns = await _namespace(client, auth_headers)
    foreign = str(ObjectId())
    real = mod.set_unless_locked

    async def another_deletion_wins_first(namespace, fields):
        if answer == "locked":
            await Namespace.get_motor_collection().update_one(
                {"_id": ns.id}, {"$set": {"status": "locked", "deletion_journal_id": foreign}},
            )
        else:
            await Namespace.get_motor_collection().delete_one({"_id": ns.id})
        return await real(namespace, fields)

    async def fail_discard(*_a, **_k):
        raise OperationFailure("not primary", code=10107)

    monkeypatch.setattr(mod, "set_unless_locked", another_deletion_wins_first)
    monkeypatch.setattr(mod, "_discard_unstarted", fail_discard)

    r = await client.delete(f"{NS}/{ns.prefix}", headers=auth_headers)

    assert r.status_code == (404 if answer == "gone" else 409), r.text
    left = await DeletionJournal.find_one({"namespace": ns.prefix})
    assert left is not None and left.building


@pytest.mark.asyncio
async def test_an_unstamped_lock_is_not_its_journals_even_with_the_same_id(
    client, auth_headers,
):
    """Only the stamp names the deletion that owns a lock: a journal of the
    same namespace id does not resume onto a lock that carries none."""
    ns = await _namespace(client, auth_headers)
    await _lock_under(ns.prefix, ns.namespace_id, None)
    await _entry_in(ns.prefix)
    await _journal_with_steps(ns.prefix, ns.namespace_id)

    r = await client.post(f"{NS}/{ns.prefix}/resume-delete", headers=auth_headers)

    assert r.status_code == 409, r.text
    assert await _entries(ns.prefix) == 1
    kept = await Namespace.find_one({"prefix": ns.prefix})
    assert kept is not None and kept.status == "locked"


@pytest.mark.asyncio
async def test_a_lock_stamped_by_nobody_is_still_freed_by_resume(client, auth_headers):
    """A namespace locked with no stamp and no journal is freed by
    resume-delete: it builds the journal and finishes the deletion."""
    ns = await _namespace(client, auth_headers)
    await _lock_under(ns.prefix, ns.namespace_id, None)

    r = await client.post(f"{NS}/{ns.prefix}/resume-delete", headers=auth_headers)

    assert r.status_code == 200, r.text
    assert await Namespace.find_one({"prefix": ns.prefix}) is None


@pytest.mark.asyncio
async def test_resume_stamps_the_journal_it_builds_for_an_unstamped_lock(
    client, auth_headers, monkeypatch,
):
    ns = await _namespace(client, auth_headers)
    await _lock_under(ns.prefix, ns.namespace_id, None)
    svc = NamespaceDeletionService()
    seen: list[str | None] = []

    async def look(journal):
        live = await Namespace.find_one({"prefix": ns.prefix})
        seen.append(live.deletion_journal_id if live else None)

    monkeypatch.setattr(svc, "_execute_journal", look)
    journal = await svc.resume_deletion(ns.prefix, requested_by="t")

    assert seen == [str(journal.id)], seen
    assert journal.status == "in_progress"


@pytest.mark.asyncio
async def test_the_journal_built_for_a_foreign_lock_deletes_nothing(client, auth_headers):
    """A lock another deletion stamped is not taken over: the journal built for
    it cannot write its stamp onto the record, and every step then keeps the
    name it cannot prove its own."""
    ns = await _namespace(client, auth_headers)
    foreign = str(ObjectId())
    await _lock_under(ns.prefix, ns.namespace_id, foreign)
    await _entry_in(ns.prefix)

    r = await client.post(f"{NS}/{ns.prefix}/resume-delete", headers=auth_headers)

    assert r.status_code == 200, r.text
    assert await _entries(ns.prefix) == 1
    kept = await Namespace.find_one({"prefix": ns.prefix})
    assert kept is not None and kept.deletion_journal_id == foreign
    built = await DeletionJournal.find_one(
        {"namespace": ns.prefix}, sort=[("requested_at", -1)],
    )
    assert built is not None and built.status == "completed_with_warnings", built


@pytest.mark.asyncio
async def test_the_stamp_clears_with_the_lock(client, auth_headers, monkeypatch):
    """Giving a namespace back clears the stamp with the lock, so the next
    deletion of the name owns its lock from its first write."""
    ns = await _namespace(client, auth_headers)
    svc = _svc(monkeypatch)
    store = mod._write_journal
    attempts = {"n": 0}

    async def fail_the_first_store(journal, fields):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise OperationFailure("not primary", code=10107)
        return await store(journal, fields)

    monkeypatch.setattr(mod, "_write_journal", fail_the_first_store)
    with pytest.raises(DeletionNotStarted):
        await svc.start_deletion(ns.prefix, requested_by="first")
    assert (await Namespace.find_one({"prefix": ns.prefix})).deletion_journal_id is None

    second = await svc.start_deletion(ns.prefix, requested_by="second")
    assert second.status == "completed"
    assert await Namespace.find_one({"prefix": ns.prefix}) is None


@pytest.mark.asyncio
async def test_the_loop_does_not_take_a_journal_an_open_lock_disowns(
    client, auth_headers, monkeypatch,
):
    """A building journal whose namespace is locked under another journal's
    stamp never started this deletion: the journal is discarded, not finished
    onto the foreign lock."""
    ns = await _namespace(client, auth_headers)
    foreign = str(ObjectId())
    await _lock_under(ns.prefix, ns.namespace_id, foreign)
    abandoned = DeletionJournal(
        namespace=ns.prefix, namespace_id=ns.namespace_id, building=True,
        run_token="dead-run",
        run_heartbeat=datetime.now(UTC) - mod._CLAIM_LEASE - timedelta(minutes=1),
    )
    await abandoned.insert()
    svc = _svc(monkeypatch)

    assert await svc.recover_incomplete_deletions() == 0

    assert await DeletionJournal.get(abandoned.id) is None
    kept = await Namespace.find_one({"prefix": ns.prefix})
    assert kept is not None and kept.deletion_journal_id == foreign
