"""A run that has lost its deletion journal leaves the lock alone.

A deletion whose run stops writing for longer than the lease can be taken
over by another run, which goes on deleting under the same journal and so the
same stamp on the namespace lock. When the first run's build then fails, its
undo must not unlock the namespace: the deletion is alive in the run that
holds the journal. The undo checks this run's claim before the unlock, and a
run that lost it gives nothing back.

Provenance: CASE-1611.
"""

import uuid
from datetime import UTC, datetime

import pytest
from pymongo.errors import OperationFailure

from registry.models.deletion_journal import DeletionJournal
from registry.models.namespace import Namespace
from registry.services.namespace_deletion import (
    DeletionAlreadyRunning,
    NamespaceDeletionService,
)

NS = "/api/registry/namespaces"


@pytest.mark.asyncio
async def test_a_build_failing_after_a_takeover_leaves_the_lock_to_the_new_run(
    client, auth_headers, monkeypatch,
):
    prefix = f"c1611-{uuid.uuid4().hex[:8]}"
    r = await client.put(f"{NS}/{prefix}", json={"deletion_mode": "full"}, headers=auth_headers)
    assert r.status_code == 200, r.text
    svc = NamespaceDeletionService()
    monkeypatch.setattr(svc, "start_recovery", lambda: None)

    async def taken_over_then_failing(*_a, **_k):
        # What a recovery run's claim writes, while this run is still building.
        await DeletionJournal.get_motor_collection().update_one(
            {"namespace": prefix},
            {"$set": {"run_token": "recovery-run", "run_heartbeat": datetime.now(UTC)}},
        )
        raise OperationFailure("not primary", code=10107)

    monkeypatch.setattr(svc, "_build_journal", taken_over_then_failing)
    with pytest.raises(DeletionAlreadyRunning):
        await svc.start_deletion(prefix, requested_by="t")

    journal = await DeletionJournal.find_one({"namespace": prefix})
    assert journal is not None and journal.run_token == "recovery-run"
    ns = await Namespace.find_one({"prefix": prefix})
    assert ns is not None and ns.status == "locked"
    assert ns.deletion_journal_id == str(journal.id)
