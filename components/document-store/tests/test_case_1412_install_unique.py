"""One document_id names one document install-wide.

A document_id IS its Registry entry_id, and the Registry's index on entry_id is
global (docs/uniqueness-and-identity.md Tier 1), so the same id in two
namespaces is corruption, not a second document. Nothing said so in the store:
the only id constraint on the documents collection led with namespace, and every
resolution after the per-namespace write gate looks a document up by id alone —
get, soft delete, hard delete. One id in two namespaces therefore let a read
answer another namespace's row, and let a hard delete ask `deletion_mode` of a
namespace nobody named.

The state was reachable, which is how CASE-1274 left it unsettled: an
ID-preserving restore writes its rows straight to MongoDB, documents BEFORE the
Registry entries whose global index does refuse, so a colliding archive landed
its documents and failed afterwards. Three things close it here:

- the store indexes `(document_id, version)` unique install-wide, built at
  startup so an install already holding a collision still starts;
- restore and merge refuse an id that is not theirs before writing anything;
- the integrity scan names the duplicate the index cannot express — one id at
  two different versions, which is what an interrupted restore leaves.
"""

from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import IndexModel
from pymongo.errors import DuplicateKeyError
from wip_archive.models import EntityCounts, Manifest, NamespaceConfig, NamespaceEntry

from document_store.models.document import (
    INSTALL_UNIQUE_DOCUMENT_ID_INDEX,
    SUPERSEDED_DOCUMENT_ID_INDEX,
    Document,
    DocumentStatus,
    ensure_install_unique_document_id_index,
)
from document_store.services.backup_engine import (
    COLLECTION_MAP,
    DirectRestoreEngine,
    RestoreEngineError,
)
from document_store.services.integrity_service import check_all_documents

from .test_integrity_service import (  # noqa: F401  (db, _document are fixtures/helpers)
    NAMESPACE,
    OTHER_NAMESPACE,
    _document,
    db,
)

SRC = "c1412-src"
HOLDER = "c1412-holder"
ALL_NS = [SRC, HOLDER, "c1412-other", "integrity-ns", "integrity-other-ns"]
SHARED_ID = "019a0000-0000-7000-8000-000000c14120"
FREE_ID = "019a0000-0000-7000-8000-000000c14121"

NS_INDEX = IndexModel(
    [("namespace", 1), ("document_id", 1), ("version", 1)],
    unique=True,
    name=SUPERSEDED_DOCUMENT_ID_INDEX,
)


def _row(namespace: str, document_id: str, *, version: int = 1) -> dict:
    return {
        "namespace": namespace, "document_id": document_id,
        "template_id": "T1412", "template_version": 1, "template_value": "T1412",
        "identity_hash": f"h-{document_id}-v{version}", "version": version,
        "data": {"x": version}, "status": DocumentStatus.ACTIVE.value,
    }


async def _index_names() -> set[str]:
    return {
        index["name"]
        async for index in Document.get_motor_collection().list_indexes()
    }


# --- the store's constraint ----------------------------------------------------


@pytest.mark.asyncio
async def test_one_id_at_one_version_cannot_be_held_by_two_namespaces(client):
    await Document(**_row("wip", SHARED_ID)).insert()

    with pytest.raises(DuplicateKeyError):
        await Document(**_row("xns-closed", SHARED_ID)).insert()


@pytest.mark.asyncio
async def test_startup_builds_the_install_wide_index_and_retires_the_scoped_one(client):
    names = await _index_names()

    assert INSTALL_UNIQUE_DOCUMENT_ID_INDEX.document["name"] in names
    assert SUPERSEDED_DOCUMENT_ID_INDEX not in names


@pytest.mark.asyncio
async def test_an_id_at_two_versions_is_two_rows_the_index_cannot_refuse(client):
    """What the index cannot express, and the integrity check below exists for:
    the ghost an interrupted restore leaves, at a version the first namespace
    does not use."""
    await Document(**_row("wip", SHARED_ID)).insert()
    await Document(**_row("xns-closed", SHARED_ID, version=2)).insert()

    assert await Document.find({"document_id": SHARED_ID}).count() == 2


@pytest.mark.asyncio
async def test_an_install_already_holding_a_collision_starts_and_says_so(client):
    collection = Document.get_motor_collection()
    await collection.drop_index(INSTALL_UNIQUE_DOCUMENT_ID_INDEX.document["name"])
    await collection.create_indexes([NS_INDEX])
    await Document(**_row("wip", SHARED_ID)).insert()
    await Document(**_row("xns-closed", SHARED_ID)).insert()

    groups = await ensure_install_unique_document_id_index()

    assert [group["_id"] for group in groups] == [{"document_id": SHARED_ID, "version": 1}]
    assert sorted(groups[0]["namespaces"]) == ["wip", "xns-closed"]
    names = await _index_names()
    # The strict index is missing, so the weaker one is kept: it is all that
    # still keeps a fresh collision from landing while an operator resolves it.
    assert SUPERSEDED_DOCUMENT_ID_INDEX in names
    assert INSTALL_UNIQUE_DOCUMENT_ID_INDEX.document["name"] not in names


@pytest.mark.asyncio
async def test_the_index_is_built_once_the_collision_is_gone(client):
    collection = Document.get_motor_collection()
    await collection.drop_index(INSTALL_UNIQUE_DOCUMENT_ID_INDEX.document["name"])
    await collection.create_indexes([NS_INDEX])

    assert await ensure_install_unique_document_id_index() == []
    names = await _index_names()
    assert INSTALL_UNIQUE_DOCUMENT_ID_INDEX.document["name"] in names
    assert SUPERSEDED_DOCUMENT_ID_INDEX not in names


# --- restore and refuse the ids that are not theirs --------------------------


@pytest_asyncio.fixture
async def mongo(session_mongo_client):
    from tests.conftest import _ensure_beanie

    await _ensure_beanie(session_mongo_client)
    client = AsyncIOMotorClient(os.environ["MONGO_URI"])

    async def _clear():
        for db_name, coll_name in COLLECTION_MAP.values():
            await client[db_name][coll_name].delete_many({"namespace": {"$in": ALL_NS}})

    await _clear()
    yield client
    await _clear()
    client.close()


def _reader(per_namespace: dict[str, dict[str, list[dict]]]) -> MagicMock:
    """A stand-in reader over a v3 archive carrying ``per_namespace``."""
    manifest = Manifest(
        format_version="3.0",
        namespaces=[
            NamespaceEntry(
                prefix=ns,
                namespace_config=NamespaceConfig(
                    namespace_id="019a0000-0000-7000-8000-0000000c1412", prefix=ns,
                    isolation_mode="open",
                ),
                counts=EntityCounts(),
            )
            for ns in per_namespace
        ],
        counts=EntityCounts(),
    )
    reader = MagicMock()
    reader.read_manifest = MagicMock(return_value=manifest)
    reader.read_manifest_raw = MagicMock(return_value={})
    reader.list_namespaces = MagicMock(return_value=list(per_namespace))
    reader.list_blobs = MagicMock(return_value=[])
    reader.entity_count = MagicMock(
        side_effect=lambda et, namespace=None: len(per_namespace.get(namespace, {}).get(et, []))
    )
    reader.read_entities = MagicMock(
        side_effect=lambda et, namespace=None: [
            dict(e) for e in per_namespace.get(namespace, {}).get(et, [])
        ]
    )
    reader.__enter__ = MagicMock(return_value=reader)
    reader.__exit__ = MagicMock(return_value=None)
    return reader


def _engine(mongo) -> DirectRestoreEngine:
    """An engine whose Registry and reporting steps are recorded, not run: the
    refusal this tests comes before any of them."""
    engine = DirectRestoreEngine(mongo, None, lambda _e: None, registry_base_url="http://registry")
    engine._upsert_namespace = AsyncMock()
    engine._advance_registry_counters = AsyncMock()
    engine._claim_inserted_entries = AsyncMock(side_effect=lambda ns, batch: (len(batch), 0))
    engine._report_claims = MagicMock()
    return engine


async def _documents_in(mongo, namespace: str) -> list[str]:
    db_name, coll_name = COLLECTION_MAP["documents"]
    return sorted([
        row["document_id"]
        async for row in mongo[db_name][coll_name].find(
            {"namespace": namespace}, {"document_id": 1}
        )
    ])


async def _seed_holder(mongo, document_id: str) -> None:
    db_name, coll_name = COLLECTION_MAP["documents"]
    await mongo[db_name][coll_name].insert_one(_row(HOLDER, document_id))


async def _restore(mongo, reader, **kwargs) -> None:
    engine = _engine(mongo)
    with patch("document_store.services.backup_engine.ArchiveReader", return_value=reader):
        await engine.run_restore(MagicMock(), kwargs.pop("target", SRC), **kwargs)


async def _merge(mongo, reader, **kwargs) -> None:
    engine = _engine(mongo)
    with patch("document_store.services.backup_engine.ArchiveReader", return_value=reader):
        await engine.run_merge(MagicMock(), "", **kwargs)


@pytest.mark.asyncio
async def test_a_restore_of_ids_another_namespace_holds_is_refused(mongo):
    await _seed_holder(mongo, SHARED_ID)
    reader = _reader({SRC: {"documents": [_row(SRC, SHARED_ID)]}})

    with pytest.raises(RestoreEngineError, match="unique install-wide"):
        await _restore(mongo, reader, skip_files=True)


@pytest.mark.asyncio
async def test_a_refused_restore_writes_no_row(mongo):
    await _seed_holder(mongo, SHARED_ID)
    reader = _reader({SRC: {"documents": [_row(SRC, SHARED_ID), _row(SRC, FREE_ID)]}})

    with pytest.raises(RestoreEngineError, match=SHARED_ID):
        await _restore(mongo, reader, skip_files=True)

    assert await _documents_in(mongo, SRC) == []
    assert await _documents_in(mongo, HOLDER) == [SHARED_ID]


@pytest.mark.asyncio
async def test_a_dry_run_refuses_what_the_real_run_refuses(mongo):
    await _seed_holder(mongo, SHARED_ID)
    reader = _reader({SRC: {"documents": [_row(SRC, SHARED_ID)]}})

    with pytest.raises(RestoreEngineError, match="unique install-wide"):
        await _restore(mongo, reader, skip_files=True, dry_run=True)

    assert await _documents_in(mongo, SRC) == []


@pytest.mark.asyncio
async def test_an_id_held_by_the_namespace_it_is_written_to_is_not_a_collision(mongo):
    await _seed_holder(mongo, SHARED_ID)
    engine = _engine(mongo)
    reader = _reader({HOLDER: {"documents": [_row(HOLDER, SHARED_ID)]}})

    # A merge into a namespace that already holds the ids is what a merge is:
    # on_clash decides those, and nothing here refuses them.
    await engine._refuse_document_ids_held_elsewhere(
        reader, [(HOLDER, HOLDER)], skip_documents=False, mode="Merge",
    )


@pytest.mark.asyncio
async def test_a_restore_that_writes_no_documents_is_not_judged_on_their_ids(mongo):
    await _seed_holder(mongo, SHARED_ID)
    engine = _engine(mongo)
    reader = _reader({SRC: {"documents": [_row(SRC, SHARED_ID)]}})

    await engine._refuse_document_ids_held_elsewhere(
        reader, [(SRC, SRC)], skip_documents=True, mode="Restore",
    )


@pytest.mark.asyncio
async def test_an_archive_carrying_one_id_in_two_of_its_namespaces_is_refused(mongo):
    """Two archived namespaces, two targets, one id: the run itself would put
    the id in two namespaces, whatever this install already holds."""
    reader = _reader({
        SRC: {"documents": [_row(SRC, SHARED_ID)]},
        HOLDER: {"documents": [_row(HOLDER, SHARED_ID)]},
    })

    with pytest.raises(RestoreEngineError, match="unique install-wide"):
        await _restore(mongo, reader, target="", skip_files=True)

    assert await _documents_in(mongo, SRC) == []
    assert await _documents_in(mongo, HOLDER) == []


@pytest.mark.asyncio
async def test_a_merge_is_refused_before_any_namespace_is_written(mongo):
    await _seed_holder(mongo, SHARED_ID)
    other = "c1412-other"
    reader = _reader({
        other: {"documents": [_row(other, FREE_ID)]},
        SRC: {"documents": [_row(SRC, SHARED_ID)]},
    })

    with pytest.raises(RestoreEngineError, match=SHARED_ID):
        await _merge(mongo, reader, namespace_map={SRC: SRC, other: other})

    assert await _documents_in(mongo, SRC) == []
    assert await _documents_in(mongo, other) == []


@pytest.mark.asyncio
async def test_ids_the_run_never_writes_do_not_stop_the_run(mongo):
    """Only document ids the archive actually carries are matched, so a
    collision on an id nobody writes cannot refuse the run."""
    await _seed_holder(mongo, SHARED_ID)
    reader = _reader({SRC: {"documents": [_row(SRC, FREE_ID)]}})

    await _engine(mongo)._refuse_document_ids_held_elsewhere(
        reader, [(SRC, SRC)], skip_documents=False, mode="Restore",
    )


# --- the integrity scan names what the index cannot express --------------------


@pytest.mark.asyncio
async def test_a_scan_names_an_id_held_by_two_namespaces(db):  # noqa: F811  (the db fixture, imported from test_integrity_service)
    await _document(SHARED_ID)
    await _document(SHARED_ID, namespace=OTHER_NAMESPACE, version=2)

    result = await check_all_documents(namespace=NAMESPACE)

    assert result.status == "error"
    assert result.summary.duplicate_document_ids == 1
    [issue] = [i for i in result.issues if i.type == "duplicate_document_id"]
    assert issue.document_id == SHARED_ID
    assert OTHER_NAMESPACE in issue.message


@pytest.mark.asyncio
async def test_an_unscoped_scan_names_one_id_once(db):  # noqa: F811  (the db fixture, imported from test_integrity_service)
    """Without a namespace filter the scan walks both rows of the collision; it
    reports the id, not the row."""
    await _document(SHARED_ID)
    await _document(SHARED_ID, namespace=OTHER_NAMESPACE, version=2)

    result = await check_all_documents()

    assert [i.document_id for i in result.issues if i.type == "duplicate_document_id"] == [
        SHARED_ID
    ]
    assert result.summary.duplicate_document_ids == 1


@pytest.mark.asyncio
async def test_an_id_held_once_is_healthy(db):  # noqa: F811  (the db fixture, imported from test_integrity_service)
    await _document(SHARED_ID)
    await _document("D-other", namespace=OTHER_NAMESPACE)

    result = await check_all_documents()

    assert [i.type for i in result.issues if i.type == "duplicate_document_id"] == []
    assert result.summary.duplicate_document_ids == 0
