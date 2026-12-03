"""Merge apply: what the merge writes is what the services would have written
(CASE-1097).

1. File reference counts follow the documents the merge writes.
2. An overwrite in place (versioned: false) stores dates as dates.
3. A batch insert that fails partway never leaves two active versions.
4. An overwrite whose archive copy equals the target's adds no version.
5. Reporting is verified after the documents move, never between the
   definitions and the documents.

The real engine against the real test MongoDB, archive stubbed, as in
test_merge_restore.py (whose helpers these tests use).
"""

from __future__ import annotations

import os
from datetime import datetime
from unittest.mock import patch

import pytest
import pytest_asyncio
from motor.motor_asyncio import AsyncIOMotorClient

from document_store.services.backup_engine import (
    COLLECTION_MAP,
    DirectRestoreEngine,
    RestoreEngineError,
)
from tests.test_merge_restore import (
    NAMESPACE,
    _all_collections,
    _archive,
    _document,
    _rows,
    _run_merge,
    _seed,
    _seed_namespace,
    _template,
)


@pytest_asyncio.fixture
async def mongo(session_mongo_client):
    """A real client, with this suite's namespace cleared before and after."""
    from tests.conftest import _ensure_beanie

    await _ensure_beanie(session_mongo_client)
    client = AsyncIOMotorClient(os.environ.get("MONGO_URI", "mongodb://localhost:27017/"))

    async def _clear():
        for db_name, coll_name in _all_collections():
            key = "prefix" if coll_name == "namespaces" else "namespace"
            await client[db_name][coll_name].delete_many({key: NAMESPACE})

    await _clear()
    yield client
    await _clear()
    client.close()


def _file(file_id, count=0):
    return {
        "file_id": file_id,
        "namespace": NAMESPACE,
        "filename": f"{file_id}.bin",
        "status": "active",
        "reference_count": count,
    }


def _doc(version, *, doc_id, ident, data=None, files=()):
    row = _document(version, doc_id=doc_id, data=data)
    row["identity_hash"] = ident
    row["file_references"] = [{"field_path": "f", "file_id": f} for f in files]
    return row


async def _counts(mongo):
    return {f["file_id"]: f["reference_count"] for f in await _rows(mongo, "files")}


async def _active(mongo, doc_id):
    return sorted(
        d["version"] for d in await _rows(mongo, "documents")
        if d["document_id"] == doc_id and d["status"] == "active"
    )


# ── 1. reference counts ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_merged_in_document_counts_as_a_reference(mongo):
    await _seed_namespace(mongo)
    await _seed(mongo, "templates", [_template()])
    await _seed(mongo, "files", [_file("F1")])

    await _run_merge(mongo, _archive({
        "documents": [_doc(1, doc_id="D2", ident="h2", files=["F1"])],
    }))

    assert (await _counts(mongo))["F1"] == 1


@pytest.mark.asyncio
async def test_an_overwrite_moves_the_count_to_the_new_heads_files(mongo):
    await _seed_namespace(mongo)
    await _seed(mongo, "templates", [_template()])
    await _seed(mongo, "files", [_file("F1", count=1), _file("F2")])
    await _seed(mongo, "documents", [_doc(1, doc_id="D1", ident="h1", files=["F1"])])

    await _run_merge(mongo, _archive({
        "documents": [_doc(1, doc_id="D1", ident="h1", data={"n": "new"}, files=["F2"])],
    }), on_clash="overwrite", older_versions="retire")

    # The retired version no longer holds F1; the new head holds F2.
    assert await _counts(mongo) == {"F1": 0, "F2": 1}


@pytest.mark.asyncio
async def test_only_the_head_counts_when_older_versions_keep_leaves_one_active(mongo):
    """keep leaves the overwritten version active, but a document's edit or
    delete releases only its head's references: the recount counts the head
    alone, as document writes do, so the count stays in step with them."""
    await _seed_namespace(mongo)
    await _seed(mongo, "templates", [_template()])
    await _seed(mongo, "files", [_file("F1", count=1), _file("F2")])
    await _seed(mongo, "documents", [_doc(1, doc_id="D1", ident="h1", files=["F1"])])

    await _run_merge(mongo, _archive({
        "documents": [_doc(1, doc_id="D1", ident="h1", data={"n": "new"}, files=["F2"])],
    }), on_clash="overwrite", older_versions="keep")

    assert await _active(mongo, "D1") == [1, 2]
    assert await _counts(mongo) == {"F1": 0, "F2": 1}


@pytest.mark.asyncio
async def test_a_head_naming_a_file_twice_holds_it_twice(mongo):
    """Document writes count one per file_references entry; so does the
    recount, or a later edit dropping both entries would take a shared
    file's count to 0 while another document still holds it."""
    await _seed_namespace(mongo)
    await _seed(mongo, "templates", [_template()])
    await _seed(mongo, "files", [_file("F1")])
    twice = _doc(1, doc_id="D2", ident="h2", files=["F1"])
    twice["file_references"].append({"field_path": "g", "file_id": "F1"})

    await _run_merge(mongo, _archive({
        "documents": [twice, _doc(1, doc_id="D3", ident="h3", files=["F1"])],
    }))

    assert (await _counts(mongo))["F1"] == 3


@pytest.mark.asyncio
async def test_a_failed_merge_still_recounts_what_it_wrote(mongo, monkeypatch):
    await _seed_namespace(mongo)
    await _seed(mongo, "templates", [_template()])
    await _seed(mongo, "files", [_file("F1")])
    from document_store.services import backup_engine

    real = backup_engine.DirectRestoreEngine._merge_documents

    async def documents_then_fail(self, *args, **kwargs):
        await real(self, *args, **kwargs)
        raise backup_engine.RestoreEngineError("stopped after the documents")

    monkeypatch.setattr(backup_engine.DirectRestoreEngine, "_merge_documents", documents_then_fail)
    with pytest.raises(Exception, match="stopped after the documents"):
        await _run_merge(mongo, _archive({
            "documents": [_doc(1, doc_id="D2", ident="h2", files=["F1"])],
        }))

    assert (await _counts(mongo))["F1"] == 1



@pytest.mark.asyncio
async def test_a_failed_recount_after_a_complete_merge_is_a_warning(mongo, monkeypatch):
    """CASE-1342 (review of a3893e1a, R6): every write landed and only the
    recount failed. The merge is complete, so the job does not fail on it:
    a warning says the counts may be stale, and the phases after the write
    (provenance among them) still run."""
    await _seed_namespace(mongo)
    await _seed(mongo, "templates", [_template()])
    await _seed(mongo, "files", [_file("F1")])
    from document_store.services import backup_engine

    async def recount_fails(self, namespace):
        raise RuntimeError("mongo blip")

    provenance: list[str] = []
    real_provenance = backup_engine.DirectRestoreEngine._write_restore_provenance

    async def record_provenance(self, *args, **kwargs):
        provenance.append("written")
        return await real_provenance(self, *args, **kwargs)

    monkeypatch.setattr(
        backup_engine.DirectRestoreEngine, "_recount_file_references", recount_fails,
    )
    monkeypatch.setattr(
        backup_engine.DirectRestoreEngine, "_write_restore_provenance", record_provenance,
    )
    events: list = []
    await _run_merge(mongo, _archive({
        "documents": [_doc(1, doc_id="D2", ident="h2", files=["F1"])],
    }), events)

    warnings = [e.message for e in events if e.phase == "warning"]
    assert any("recount after the merge failed (mongo blip)" in w for w in warnings), warnings
    assert provenance == ["written"]


ELSEWHERE = "merge-elsewhere-ns"


async def _elsewhere(mongo, entity_type, rows=None):
    """Rows of another namespace (seeded when ``rows`` is given), cleared by
    the caller's finally: the fixture clears only NAMESPACE."""
    db_name, coll_name = COLLECTION_MAP[entity_type]
    coll = mongo[db_name][coll_name]
    if rows is not None:
        await coll.insert_many([dict(r, namespace=ELSEWHERE) for r in rows])
    return coll


async def _clear_elsewhere(mongo):
    for entity_type in ("files", "documents"):
        await (await _elsewhere(mongo, entity_type)).delete_many({"namespace": ELSEWHERE})


@pytest.mark.asyncio
async def test_a_reference_from_another_namespace_keeps_its_count(mongo):
    """F1 lives in the merge target and is referenced by a document in
    another namespace; a merge into the target that never touches it must
    not zero its count (a non-forced delete would then succeed)."""
    try:
        await _seed_namespace(mongo)
        await _seed(mongo, "templates", [_template()])
        await _seed(mongo, "files", [_file("F1", count=1)])
        await _elsewhere(mongo, "documents", [_doc(1, doc_id="DX", ident="hx", files=["F1"])])

        await _run_merge(mongo, _archive({
            "documents": [_doc(1, doc_id="D2", ident="h2")],
        }))

        files = await _rows(mongo, "files")
        assert [(f["file_id"], f["reference_count"], f["status"]) for f in files] == [("F1", 1, "active")]
    finally:
        await _clear_elsewhere(mongo)


@pytest.mark.asyncio
async def test_a_merged_document_raises_a_file_in_another_namespace(mongo):
    """A merged-in document references a file stored in another namespace:
    that file's count follows it too."""
    try:
        await _seed_namespace(mongo)
        await _seed(mongo, "templates", [_template()])
        files = await _elsewhere(mongo, "files", [dict(_file("FX"), status="orphan")])

        await _run_merge(mongo, _archive({
            "documents": [_doc(1, doc_id="D3", ident="h3", files=["FX"])],
        }))

        fx = await files.find_one({"namespace": ELSEWHERE, "file_id": "FX"})
        assert (fx["reference_count"], fx["status"]) == (1, "active")
    finally:
        await _clear_elsewhere(mongo)


# ── 2. dates on an overwrite in place ─────────────────────────────────


@pytest.mark.asyncio
async def test_an_overwrite_in_place_stores_dates_as_dates(mongo):
    await _seed_namespace(mongo)
    await _seed(mongo, "templates", [_template(versioned=False)])
    await _seed(mongo, "documents", [_doc(1, doc_id="D1", ident="h1")])
    incoming = _doc(1, doc_id="D1", ident="h1", data={"n": "archive"})
    incoming["created_at"] = "2026-01-02T03:04:05+00:00"
    incoming["updated_at"] = "2026-01-02T03:04:05+00:00"

    await _run_merge(mongo, _archive({"documents": [incoming]}), on_clash="overwrite")

    [doc] = await _rows(mongo, "documents")
    assert doc["data"]["n"] == "archive"
    assert isinstance(doc["created_at"], datetime)
    assert isinstance(doc["updated_at"], datetime)


# ── 3. a partial insert ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_partial_insert_never_leaves_two_active_versions(mongo):
    await _seed_namespace(mongo)
    await _seed(mongo, "templates", [_template()])
    await _seed(mongo, "documents", [
        _doc(1, doc_id="D1", ident="h1"),
        _doc(1, doc_id="D2", ident="h2"),
    ])
    real = DirectRestoreEngine._insert_batch

    async def first_row_then_fail(self, collection, batch, entity_type):
        if entity_type == "documents" and len(batch) > 1:
            await real(self, collection, batch[:1], entity_type)
            raise RestoreEngineError("Bulk insert failed for documents: 1 errors out of 2")
        await real(self, collection, batch, entity_type)

    with (
        patch.object(DirectRestoreEngine, "_insert_batch", first_row_then_fail),
        pytest.raises(RestoreEngineError, match="Bulk insert failed"),
    ):
        await _run_merge(mongo, _archive({"documents": [
            _doc(1, doc_id="D1", ident="h1", data={"n": "a1"}),
            _doc(1, doc_id="D2", ident="h2", data={"n": "a2"}),
        ]}), on_clash="overwrite", older_versions="retire")

    landed = {d["document_id"] for d in await _rows(mongo, "documents") if d["version"] == 2}
    assert len(landed) == 1
    for doc_id in ("D1", "D2"):
        assert len(await _active(mongo, doc_id)) == 1, doc_id


async def _merge_with_a_failing_insert_and(mongo, broken: str, older_versions: str = "retire"):
    """Run an overwriting merge whose batch insert fails partway with a driver
    error, while the named recovery step fails too."""
    from pymongo.errors import AutoReconnect

    from document_store.services import backup_engine

    await _seed_namespace(mongo)
    await _seed(mongo, "templates", [_template()])
    await _seed(mongo, "documents", [
        _doc(1, doc_id="D1", ident="h1"),
        _doc(1, doc_id="D2", ident="h2"),
    ])
    real = DirectRestoreEngine._insert_batch

    async def first_row_then_drop(self, collection, batch, entity_type):
        if entity_type == "documents" and len(batch) > 1:
            await real(self, collection, batch[:1], entity_type)
            raise AutoReconnect("connection closed mid-batch")
        await real(self, collection, batch, entity_type)

    async def still_down(*args, **kwargs):
        raise AutoReconnect("still down")

    target = (
        patch.object(DirectRestoreEngine, "_landed_rows", still_down) if broken == "check"
        else patch.object(backup_engine, "_retire_superseded", still_down)
    )
    with (
        patch.object(DirectRestoreEngine, "_insert_batch", first_row_then_drop),
        target,
        pytest.raises(RestoreEngineError) as raised,
    ):
        await _run_merge(mongo, _archive({"documents": [
            _doc(1, doc_id="D1", ident="h1", data={"n": "a1"}),
            _doc(1, doc_id="D2", ident="h2", data={"n": "a2"}),
        ]}), on_clash="overwrite", older_versions=older_versions)
    return raised.value


@pytest.mark.asyncio
async def test_a_landed_check_that_fails_too_still_raises_the_insert_error(mongo):
    error = await _merge_with_a_failing_insert_and(mongo, "check")
    message = str(error)
    assert message.startswith("connection closed mid-batch"), message
    assert "could not be checked (still down)" in message
    assert "may hold two active versions" in message
    causes, cause = [], error.__cause__
    while cause is not None:
        causes.append(type(cause).__name__)
        cause = cause.__cause__
    assert "AutoReconnect" in causes, causes


@pytest.mark.asyncio
async def test_under_keep_a_failed_check_does_not_call_two_active_versions_a_fault(mongo):
    """keep leaves older versions active by design, so the error says that
    instead of warning that a document may hold two active versions."""
    error = await _merge_with_a_failing_insert_and(mongo, "check", older_versions="keep")
    message = str(error)
    assert message.startswith("connection closed mid-batch"), message
    assert "could not be checked (still down)" in message
    assert "older versions stay active, as older_versions=keep has it" in message
    assert "may hold two active versions" not in message


@pytest.mark.asyncio
async def test_a_retire_that_fails_too_still_raises_the_insert_error(mongo):
    error = await _merge_with_a_failing_insert_and(mongo, "retire")
    message = str(error)
    assert message.startswith("connection closed mid-batch"), message
    assert "1 of 2 overwriting version(s) in that batch were written" in message
    assert "could not be retired (still down)" in message


# ── 4. identical overwrites ───────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("versioned", [True, False])
async def test_an_identical_overwrite_adds_no_version(mongo, versioned):
    await _seed_namespace(mongo)
    await _seed(mongo, "templates", [_template(versioned=versioned)])
    await _seed(mongo, "documents", [_doc(1, doc_id="D1", ident="h1", data={"n": "same"})])
    before = await _rows(mongo, "documents")

    await _run_merge(mongo, _archive({
        "documents": [_doc(1, doc_id="D1", ident="h1", data={"n": "same"})],
    }), on_clash="overwrite")

    assert await _rows(mongo, "documents") == before


@pytest.mark.asyncio
async def test_a_different_overwrite_still_adds_a_version(mongo):
    await _seed_namespace(mongo)
    await _seed(mongo, "templates", [_template()])
    await _seed(mongo, "documents", [_doc(1, doc_id="D1", ident="h1", data={"n": "old"})])

    await _run_merge(mongo, _archive({
        "documents": [_doc(1, doc_id="D1", ident="h1", data={"n": "new"})],
    }), on_clash="overwrite")

    assert sorted(d["version"] for d in await _rows(mongo, "documents")) == [1, 2]


# ── 5. the reporting verdict ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_reporting_is_verified_after_the_merged_documents_are_written(mongo):
    """The batch sync a merge triggers is what builds its documents' reporting
    rows, so it runs after them. Nothing about reporting stands between the
    definitions and the documents any more."""
    await _seed_namespace(mongo)
    await _seed(mongo, "templates", [_template()])
    seen: list[int] = []

    async def verify(self, namespace, **kw):
        db_name, coll_name = COLLECTION_MAP["documents"]
        seen.append(await self._mongo[db_name][coll_name].count_documents({"namespace": namespace}))

    with patch.object(DirectRestoreEngine, "_reporting_phase_verify", verify):
        await _run_merge(mongo, _archive({
            "documents": [_doc(1, doc_id="D2", ident="h2")],
        }))

    assert seen == [1]
    assert len(await _rows(mongo, "documents")) == 1


# ── a deletion is not an identical copy ───────────────────────────────


@pytest.mark.asyncio
async def test_an_overwrite_revives_a_document_deleted_here(mongo):
    """The same content, deleted here and active in the archive: the copies
    differ in status, so overwrite writes the archive's (a revival)."""
    await _seed_namespace(mongo)
    await _seed(mongo, "templates", [_template()])
    deleted = _doc(1, doc_id="D1", ident="h1", data={"n": "same"})
    deleted["status"] = "inactive"
    await _seed(mongo, "documents", [deleted])

    await _run_merge(mongo, _archive({
        "documents": [_doc(1, doc_id="D1", ident="h1", data={"n": "same"})],
    }), on_clash="overwrite", older_versions="retire")

    assert await _active(mongo, "D1") == [2]
