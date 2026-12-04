"""A document retirement or revival the Registry cannot record is not written.

A soft delete retires the document; a write to a deleted document's identity
revives it. Each asks the Registry first: when it does not answer, or
refuses, document-store writes nothing and the item is an error
(registry_error; rule registry_unavailable for an outage), alone and in a
batch — the batch's other items stand. When the document write fails after
the Registry recorded the change, the change is undone — best effort, so a
reverse the Registry does not take is logged and left for the store's
reconcile pass — unless the document came back anyway, when the Registry is
right as it is. A failed revival leaves its own stamp on the deleted head:
the repair gives stamps back only for a row this write took from active.
"""

from datetime import datetime
from typing import Any

import pytest
from httpx import AsyncClient
from pymongo.errors import AutoReconnect

from document_store.models.document import Document, DocumentStatus
from document_store.services import document_service
from document_store.services.document_service import DocumentService
from wip_auth.registry_client import RegistryUnavailableError

PERSON = "PERSON"
URL = "/api/document-store/documents"


def _person(national_id: str, first_name: str = "John") -> dict:
    return {
        "national_id": national_id, "first_name": first_name, "last_name": "Doe",
        "birth_date": "1990-01-15", "gender": "M", "age": 34,
    }


async def _post(client: AsyncClient, auth_headers: dict, *national_ids: str) -> list[dict]:
    payload = [
        {"namespace": "wip", "template_id": PERSON, "data": _person(n)} for n in national_ids
    ]
    resp = await client.post(URL, headers=auth_headers, json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()["results"]


async def _delete(client: AsyncClient, auth_headers: dict, *document_ids: str) -> list[dict]:
    resp = await client.request(
        "DELETE", URL, headers=auth_headers, json=[{"id": d} for d in document_ids],
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["results"]


async def _active(document_id: str) -> bool:
    return await Document.find_one(
        {"document_id": document_id, "status": DocumentStatus.ACTIVE.value},
    ) is not None


@pytest.fixture
def registry(monkeypatch):
    """The in-process Registry client, with spies on the lifecycle calls."""
    client = document_service.get_registry_client()
    calls: dict[str, list[list[str]]] = {"deactivate": [], "reactivate": []}
    real = {"deactivate": client.deactivate_entries, "reactivate": client.reactivate_entries}

    def spy(verb):
        async def call(entry_ids, updated_by=None, **kw):
            calls[verb].append(list(entry_ids))
            return await real[verb](entry_ids, updated_by=updated_by, **kw)
        return call

    monkeypatch.setattr(client, "deactivate_entries", spy("deactivate"))
    monkeypatch.setattr(client, "reactivate_entries", spy("reactivate"))
    client.calls = calls
    return client


def _unreachable(monkeypatch, registry, verb, *, only: str | None = None):
    """The Registry does not answer for ``verb`` (for every entry, or only
    for the entry ``only``)."""
    passthrough = getattr(registry, f"{verb}_entries")

    async def down(entry_ids, updated_by=None, **kw):
        if only is not None and only not in entry_ids:
            return await passthrough(entry_ids, updated_by=updated_by, **kw)
        registry.calls[verb].append(list(entry_ids))
        raise RegistryUnavailableError("Registry unavailable (entries): HTTP 503")
    monkeypatch.setattr(registry, f"{verb}_entries", down)


def _refusing(monkeypatch, registry, verb):
    async def refuse(entry_ids, updated_by=None, **kw):
        registry.calls[verb].append(list(entry_ids))
        return [{"registry_id": e, "status": "error", "error": "simulated refusal"} for e in entry_ids]
    monkeypatch.setattr(registry, f"{verb}_entries", refuse)


# ── soft delete ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_delete_is_not_written_when_the_registry_does_not_answer(
    client: AsyncClient, auth_headers: dict, registry, monkeypatch,
):
    first, second = (r["document_id"] for r in await _post(client, auth_headers, "710000001", "710000002"))
    _unreachable(monkeypatch, registry, "deactivate", only=second)
    results = await _delete(client, auth_headers, first, second)
    assert results[0]["status"] == "deleted", results
    assert results[1]["status"] == "error", results
    assert results[1]["error_code"] == "registry_error"
    assert results[1]["details"] == {"rule": "registry_unavailable"}
    assert not await _active(first)
    assert await _active(second)


@pytest.mark.asyncio
async def test_a_delete_is_not_written_when_the_registry_refuses(
    client: AsyncClient, auth_headers: dict, registry, monkeypatch,
):
    [created] = await _post(client, auth_headers, "710000003")
    _refusing(monkeypatch, registry, "deactivate")
    [row] = await _delete(client, auth_headers, created["document_id"])
    assert row["status"] == "error" and row["error_code"] == "registry_error", row
    assert await _active(created["document_id"])


@pytest.mark.asyncio
async def test_a_failed_delete_write_undoes_the_registry_change(
    client: AsyncClient, auth_headers: dict, registry, monkeypatch,
):
    [created] = await _post(client, auth_headers, "710000004")
    document_id = created["document_id"]

    async def failing_retire(*args, **kwargs):
        raise RuntimeError("mongo write failed")

    # The delete's write: the row's status fields, set on the row as it is now.
    monkeypatch.setattr(DocumentService, "_retire_row", staticmethod(failing_retire))
    with pytest.raises(RuntimeError, match="mongo write failed"):
        await DocumentService().delete_document(document_id)
    assert registry.calls == {"deactivate": [[document_id]], "reactivate": [[document_id]]}


# ── revival ───────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("bulk", [False, True], ids=["single", "bulk"])
async def test_a_revival_is_not_written_when_the_registry_does_not_answer(
    client: AsyncClient, auth_headers: dict, registry, monkeypatch, bulk: bool,
):
    national_id = "720000001" if not bulk else "720000002"
    [created] = await _post(client, auth_headers, national_id)
    document_id = created["document_id"]
    await _delete(client, auth_headers, document_id)

    _unreachable(monkeypatch, registry, "reactivate")
    others = ("720000099",) if bulk else ()
    results = await _post(client, auth_headers, national_id, *others)
    assert results[0]["status"] == "error", results
    assert results[0]["error_code"] == "registry_error"
    assert results[0]["details"] == {"rule": "registry_unavailable"}
    assert not await _active(document_id)
    assert await Document.find({"document_id": document_id}).count() == 1  # no new version
    if bulk:
        assert results[1]["status"] == "created", results


@pytest.mark.asyncio
@pytest.mark.parametrize("bulk", [False, True], ids=["single", "bulk"])
async def test_a_revival_is_not_written_when_the_registry_refuses(
    client: AsyncClient, auth_headers: dict, registry, monkeypatch, bulk: bool,
):
    national_id = "720000003" if not bulk else "720000004"
    [created] = await _post(client, auth_headers, national_id)
    document_id = created["document_id"]
    await _delete(client, auth_headers, document_id)

    _refusing(monkeypatch, registry, "reactivate")
    others = ("720000098",) if bulk else ()
    results = await _post(client, auth_headers, national_id, *others)
    assert results[0]["status"] == "error" and results[0]["error_code"] == "registry_error", results
    assert not await _active(document_id)


@pytest.mark.asyncio
async def test_an_overwrite_in_place_revival_is_not_written_when_the_registry_does_not_answer(
    client: AsyncClient, auth_headers: dict, registry, monkeypatch,
):
    item = {"namespace": "wip", "template_id": "LATEST_ONLY_NOTE",
            "data": {"note_id": "N1196", "body": "first"}}
    resp = await client.post(URL, headers=auth_headers, json=[item])
    document_id = resp.json()["results"][0]["document_id"]
    await _delete(client, auth_headers, document_id)

    _unreachable(monkeypatch, registry, "reactivate")
    item["data"]["body"] = "second"
    resp = await client.post(URL, headers=auth_headers, json=[item])
    [row] = resp.json()["results"]
    assert row["status"] == "error" and row["error_code"] == "registry_error", row
    stored = await Document.find_one({"document_id": document_id})
    assert stored.status == DocumentStatus.INACTIVE
    assert stored.data["body"] == "first"


@pytest.mark.asyncio
async def test_a_failed_revival_write_undoes_the_registry_change(
    client: AsyncClient, auth_headers: dict, registry, monkeypatch,
):
    [created] = await _post(client, auth_headers, "720000005")
    document_id = created["document_id"]
    await _delete(client, auth_headers, document_id)
    registry.calls["deactivate"].clear()

    async def failing_insert(self, *args, **kwargs):
        raise RuntimeError("mongo write failed")

    monkeypatch.setattr(DocumentService, "_insert_or_restore", failing_insert)
    with pytest.raises(RuntimeError, match="mongo write failed"):
        await _post(client, auth_headers, "720000005")
    assert registry.calls == {"reactivate": [[document_id]], "deactivate": [[document_id]]}
    assert not await _active(document_id)


# The repair that gives an entity its active version back after a failed
# successor insert must only do so for an entity this write took an active row
# from. A revival "retires" the deleted head, which was already inactive;
# putting it back would undelete the document while the caller is told the
# write failed, and the Registry entry the revival recorded would stay
# revived. Only the insert fails here, so the repair runs as in production.


async def _failing_insert(self, *args, **kwargs):
    raise RuntimeError("mongo write failed")


async def _deleted(client, auth_headers, registry, national_id: str) -> str:
    [created] = await _post(client, auth_headers, national_id)
    document_id = created["document_id"]
    await _delete(client, auth_headers, document_id)
    registry.calls["deactivate"].clear()
    registry.calls["reactivate"].clear()
    return document_id


@pytest.mark.asyncio
async def test_a_failed_revival_insert_leaves_the_document_deleted(
    client: AsyncClient, auth_headers: dict, registry, monkeypatch,
):
    document_id = await _deleted(client, auth_headers, registry, "720000011")
    monkeypatch.setattr(DocumentService, "_insert_with_retry", _failing_insert)
    with pytest.raises(RuntimeError, match="mongo write failed"):
        await _post(client, auth_headers, "720000011")
    assert not await _active(document_id)
    assert registry.calls == {"reactivate": [[document_id]], "deactivate": [[document_id]]}


async def _lost_connection(self, *args, **kwargs):
    raise AutoReconnect("connection lost")


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["", "?continue_on_error=false"])
async def test_a_failed_bulk_revival_leaves_the_document_deleted(
    client: AsyncClient, auth_headers: dict, registry, monkeypatch, query,
):
    # A bulk request (two items; one alone takes the single-document path)
    # writes a revival item by item, in either mode.
    national_id = "720000012" if query else "720000013"
    document_id = await _deleted(client, auth_headers, registry, national_id)
    monkeypatch.setattr(DocumentService, "_insert_with_retry", _lost_connection)
    resp = await client.post(f"{URL}{query}", headers=auth_headers, json=[
        {"namespace": "wip", "template_id": PERSON, "data": _person(national_id)},
        {"namespace": "wip", "template_id": PERSON, "data": _person(national_id[:-1] + "9")},
    ])
    assert resp.status_code == 200, resp.text
    results = sorted(resp.json()["results"], key=lambda r: r["index"])
    assert results[0]["status"] == "error", resp.text
    assert not await _active(document_id)
    assert registry.calls["deactivate"] == [[document_id]]


# A revival stamps the deleted head with its own actor and time on the way to
# its successor version (_retire_as_read), and the repair has no stamp of that
# row to give back: _retired_stamps is empty for a row that was already
# inactive. So a failed revival leaves the attempt's stamps on a head that is
# still deleted. Accepted: the status is what carries the deletion, and the
# machine stamps report the write that last ran on the row. The delete's
# free-text note survives, because the retire step writes no note.


async def _row(document_id: str, version: int = 1) -> dict[str, Any]:
    row = await Document.get_motor_collection().find_one(
        {"document_id": document_id, "version": version},
    )
    assert row is not None, f"no version {version} of {document_id}"
    return dict(row)


@pytest.mark.asyncio
@pytest.mark.parametrize("bulk", [False, True], ids=["single", "bulk"])
async def test_a_failed_revival_leaves_its_stamp_on_the_deleted_head(
    client: AsyncClient, auth_headers: dict, registry, monkeypatch, bulk: bool,
):
    national_id = "720000051" if not bulk else "720000052"
    [created] = await _post(client, auth_headers, national_id)
    document_id = created["document_id"]
    # What this caller's identity stamps a row with, so the head's stamp after
    # the failed revival can be told from the delete's.
    actor = (await _row(document_id))["updated_by"]
    await _delete(client, auth_headers, document_id)
    delete_at = datetime(2020, 1, 1)  # a row read back raw carries naive UTC
    await Document.get_motor_collection().update_one(
        {"_id": (await _row(document_id))["_id"]},
        {"$set": {"updated_at": delete_at, "updated_by": "the-deleter",
                  "actor_note": "deleted on purpose"}},
    )
    registry.calls["deactivate"].clear()

    monkeypatch.setattr(DocumentService, "_insert_with_retry", _lost_connection)
    if bulk:
        resp = await client.post(URL, headers=auth_headers, json=[
            {"namespace": "wip", "template_id": PERSON, "data": _person(national_id)},
            {"namespace": "wip", "template_id": PERSON, "data": _person(national_id[:-1] + "9")},
        ])
        assert resp.status_code == 200, resp.text
        assert resp.json()["results"][0]["status"] == "error", resp.text
    else:
        with pytest.raises(AutoReconnect):
            await _post(client, auth_headers, national_id)

    head = await _row(document_id)
    assert head["status"] == DocumentStatus.INACTIVE.value
    assert head["updated_by"] == actor
    assert head["updated_at"] > delete_at
    assert head["actor_note"] == "deleted on purpose"
    assert registry.calls == {"reactivate": [[document_id]], "deactivate": [[document_id]]}
    assert await Document.find({"document_id": document_id}).count() == 1


def _rejecting(monkeypatch, registry, verb, *, only: str | None = None):
    """The Registry answers the lifecycle request with an error status (a
    4xx): the client raises a plain RegistryError, not an outage."""
    from wip_auth.registry_client import RegistryError

    passthrough = getattr(registry, f"{verb}_entries")

    async def reject(entry_ids, updated_by=None, **kw):
        if only is not None and only not in entry_ids:
            return await passthrough(entry_ids, updated_by=updated_by, **kw)
        registry.calls[verb].append(list(entry_ids))
        raise RegistryError("Registry rejected the request: HTTP 422")
    monkeypatch.setattr(registry, f"{verb}_entries", reject)


@pytest.mark.asyncio
async def test_a_registry_4xx_on_a_bulk_delete_is_one_item_error_not_a_500(
    client: AsyncClient, auth_headers: dict, registry, monkeypatch,
):
    # The items already deleted keep their results; the refused one is an
    # error of its own, and the response is the batch's, not a 500.
    first, second = (r["document_id"] for r in await _post(client, auth_headers, "730000001", "730000002"))
    _rejecting(monkeypatch, registry, "deactivate", only=second)
    results = await _delete(client, auth_headers, first, second)
    assert results[0]["status"] == "deleted", results
    assert results[1]["status"] == "error", results
    assert results[1]["error_code"] == "registry_error"
    assert "HTTP 422" in results[1]["error"]
    assert not await _active(first)
    assert await _active(second)


@pytest.mark.asyncio
async def test_a_registry_4xx_on_a_revival_is_an_item_error(
    client: AsyncClient, auth_headers: dict, registry, monkeypatch,
):
    [created] = await _post(client, auth_headers, "730000003")
    document_id = created["document_id"]
    await _delete(client, auth_headers, document_id)
    _rejecting(monkeypatch, registry, "reactivate")
    [row] = await _post(client, auth_headers, "730000003")
    assert row["status"] == "error" and row["error_code"] == "registry_error", row
    assert not await _active(document_id)


@pytest.mark.asyncio
async def test_after_one_outage_a_bulk_delete_asks_the_registry_no_more(
    client: AsyncClient, auth_headers: dict, registry, monkeypatch,
):
    # A Registry that hangs costs a timeout per ask; the rest of the batch
    # is refused as the same outage without asking again.
    ids = [r["document_id"] for r in await _post(client, auth_headers, "740000001", "740000002", "740000003")]
    _unreachable(monkeypatch, registry, "deactivate")
    results = await _delete(client, auth_headers, *ids)
    assert [r["status"] for r in results] == ["error"] * 3, results
    assert all(r["details"] == {"rule": "registry_unavailable"} for r in results), results
    assert registry.calls["deactivate"] == [[ids[0]]]
    for d in ids:
        assert await _active(d)


@pytest.mark.asyncio
async def test_after_one_outage_an_item_that_needs_no_registry_keeps_its_answer(
    client: AsyncClient, auth_headers: dict, registry, monkeypatch,
):
    # A document already deleted needs no Registry to be deleted again:
    # it answers "deleted" after an earlier item's outage.
    first, second = (r["document_id"] for r in await _post(client, auth_headers, "750000001", "750000002"))
    assert (await _delete(client, auth_headers, second))[0]["status"] == "deleted"
    _unreachable(monkeypatch, registry, "deactivate")
    results = await _delete(client, auth_headers, first, second)
    assert results[0]["status"] == "error", results
    assert results[0]["details"] == {"rule": "registry_unavailable"}
    assert results[1]["status"] == "deleted", results
    assert registry.calls["deactivate"][-1:] == [[first]]
    assert await _active(first)


@pytest.mark.asyncio
async def test_after_one_outage_an_older_active_version_is_refused_without_asking(
    client: AsyncClient, auth_headers: dict, registry, monkeypatch,
):
    # The latest row is inactive but an older one is active: the soft delete
    # would retire that one and ask the Registry, so it is refused unasked.
    first, second = (r["document_id"] for r in await _post(client, auth_headers, "760000001", "760000002"))
    resp = await client.post(URL, headers=auth_headers, json=[
        {"namespace": "wip", "template_id": PERSON, "data": _person("760000002", "Jane")},
    ])
    assert resp.json()["results"][0]["version"] == 2, resp.text
    collection = Document.get_motor_collection()
    await collection.update_one({"document_id": second, "version": 2},
                                {"$set": {"status": DocumentStatus.INACTIVE.value}})
    await collection.update_one({"document_id": second, "version": 1},
                                {"$set": {"status": DocumentStatus.ACTIVE.value}})
    _unreachable(monkeypatch, registry, "deactivate")
    results = await _delete(client, auth_headers, first, second)
    assert [r["status"] for r in results] == ["error", "error"], results
    assert results[1]["details"] == {"rule": "registry_unavailable"}
    assert registry.calls["deactivate"] == [[first]]
    assert await _active(second)


@pytest.mark.asyncio
async def test_a_failed_revival_gives_back_a_concurrent_head_its_retry_retired(
    client: AsyncClient, auth_headers: dict, registry,
):
    """A revival takes no active row out of service, so nothing it retired
    up front is in ``prior``. When a concurrent writer stores an active
    version in the slot first, the duplicate-key retry retires that row; if
    the retried insert then fails, the repair must give that row back, with
    its own stamps, rather than leave the document with no active version.

    And the Registry half: the document came back, so the revival the Registry
    recorded is true and the undo must leave the entry alone — retiring it
    would leave an active document with a retired entry."""
    from unittest.mock import patch

    from bson import ObjectId

    document_id = await _deleted(client, auth_headers, registry, "720000041")
    coll = Document.get_motor_collection()
    real_insert = Document.insert
    calls = 0

    async def insert(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            row = self.model_dump(by_alias=True, mode="python")
            row["_id"] = ObjectId()
            row["status"] = DocumentStatus.ACTIVE.value
            row["updated_by"] = "concurrent-writer"
            await coll.insert_one(row)
            return await real_insert(self, *args, **kwargs)
        raise AutoReconnect("connection lost")

    with patch.object(Document, "insert", insert), pytest.raises(AutoReconnect):
        await _post(client, auth_headers, "720000041")
    rows = await coll.find({"document_id": document_id}).sort("version", 1).to_list(None)
    active = [r for r in rows if r["status"] == DocumentStatus.ACTIVE.value]
    assert len(active) == 1, [(r["version"], r["status"]) for r in rows]
    assert active[0]["updated_by"] == "concurrent-writer"
    assert registry.calls == {"reactivate": [[document_id]], "deactivate": []}
