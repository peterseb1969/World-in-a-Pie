"""CASE-1612 — turning a template's sync off deletes the rows it synced.

Two templates of one namespace share a reporting table (one table_name). Both
sync, so the table holds rows of each. When one turns sync off, parity stops
counting its documents but the table still held its rows, which parity reports
as rows no syncing template counts and no sync could remove. The template event that announces sync off now deletes that
template's rows, by template_id, from every namespace schema; the other
template's rows stay, and parity is clean.
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from reporting_sync.main import init_postgres_schema
from reporting_sync.models import SyncStatus
from reporting_sync.parity import check_namespace_parity
from reporting_sync.worker import SyncWorker

from .conftest import requires_postgres
from .test_case_689_parity import _patch_http

NS = "rs1612"
TABLE = "orders_1612"


def _template(template_id: str, value: str, *, syncs: bool = True) -> dict:
    return {
        "template_id": template_id,
        "id": template_id,
        "value": value,
        "version": 1,
        "namespace": NS,
        "usage": "entity",
        "identity_fields": ["code"],
        "fields": [{"name": "code", "type": "string"}],
        "reporting": {"table_name": TABLE, "sync_enabled": syncs},
    }


def _document(n: int, template_id: str) -> dict:
    return {
        "event_type": "document.created",
        "document": {
            "document_id": f"0190d000-0000-7000-0000-{n:012d}",
            "template_id": template_id,
            "template_version": 1,
            "version": 1,
            "status": "active",
            "identity_hash": f"h{n}",
            "namespace": NS,
            "created_at": "2026-12-05T10:00:00Z",
            "created_by": "test",
            "data": {"code": f"c{n}"},
            "term_references": [],
            "file_references": [],
        },
    }


class _Store:
    """What template-store answers: one current config per template."""

    def __init__(self, *templates: dict):
        self.templates = {t["template_id"]: t for t in templates}

    async def fetch(self, template_id: str, version: int | None = None) -> dict | None:
        return self.templates.get(template_id)


def _worker(pg_pool, store: _Store, batch_sync=None) -> SyncWorker:
    status = SyncStatus(running=True, connected_to_nats=True, connected_to_postgres=True)
    worker = SyncWorker(MagicMock(), MagicMock(), pg_pool, status, batch_sync=batch_sync)
    worker._fetch_template = store.fetch  # type: ignore[method-assign]
    return worker


async def _rows(pg_pool) -> dict[str, int]:
    rows = await pg_pool.fetch(
        f'SELECT template_id, count(*) AS n FROM "{NS}"."{TABLE}__v1" GROUP BY template_id'  # nosec B608
    )
    return {r["template_id"]: r["n"] for r in rows}


async def _synced(pg_pool, store: _Store) -> SyncWorker:
    await init_postgres_schema(pg_pool)
    worker = _worker(pg_pool, store)
    for n in range(2):
        assert await worker._process_document_event(_document(n, "t-own"))
    for n in range(2, 5):
        assert await worker._process_document_event(_document(n, "t-off"))
    assert await _rows(pg_pool) == {"t-own": 2, "t-off": 3}
    return worker


async def _parity(pg_pool, store: _Store, own_documents: int):
    p_t, p_d = _patch_http(list(store.templates.values()), doc_total=own_documents)
    with p_t, p_d:
        return await check_namespace_parity(pg_pool, NS, include_counts=True)


@requires_postgres
@pytest.mark.asyncio
@pytest.mark.parametrize("off", [{"sync_enabled": False}, {"sync_strategy": "disabled"}])
async def test_turning_sync_off_deletes_only_that_templates_rows(pg_pool, off):
    store = _Store(_template("t-own", "ORDER_1612"), _template("t-off", "RETURN_1612"))
    worker = await _synced(pg_pool, store)

    store.templates["t-off"]["reporting"].update(off)
    before = await _parity(pg_pool, store, own_documents=2)
    # The template still syncing counts only its own rows; the other one's
    # rows, still in the table, belong to no template that syncs into it.
    assert [(u.table, u.rows) for u in before.unclaimed_rows] == [(TABLE, 3)]
    assert before.verdict == "failed"

    assert await worker._process_template_event(
        {"event_type": "template.updated", "template": store.templates["t-off"]}
    )

    assert await _rows(pg_pool) == {"t-own": 2}
    after = await _parity(pg_pool, store, own_documents=2)
    assert all(r.counts_match is not False for r in after.templates), after.templates
    assert after.unclaimed_rows == []


@requires_postgres
@pytest.mark.asyncio
async def test_a_template_that_still_syncs_keeps_its_rows(pg_pool):
    store = _Store(_template("t-own", "ORDER_1612"), _template("t-off", "RETURN_1612"))
    worker = await _synced(pg_pool, store)

    assert await worker._process_template_event(
        {"event_type": "template.updated", "template": store.templates["t-off"]}
    )

    assert await _rows(pg_pool) == {"t-own": 2, "t-off": 3}


@requires_postgres
@pytest.mark.asyncio
async def test_a_document_pinned_to_a_version_still_on_is_not_synced(pg_pool):
    """Whether a document syncs follows the template's latest version: a
    document pinned to a version that still says "on" would write back the
    rows that turning sync off deleted."""
    store = _Store(_template("t-own", "ORDER_1612"), _template("t-off", "RETURN_1612"))
    worker = await _synced(pg_pool, store)
    pinned_on = {**store.templates["t-off"], "reporting": {"table_name": TABLE, "sync_enabled": True}}
    latest_off = {**store.templates["t-off"], "version": 2,
                  "reporting": {"table_name": TABLE, "sync_enabled": False}}

    async def fetch(template_id: str, version: int | None = None) -> dict | None:
        if template_id == "t-off":
            return pinned_on if version == 1 else latest_off
        return store.templates.get(template_id)

    worker._fetch_template = fetch  # type: ignore[method-assign]
    assert await worker._process_template_event({"event_type": "template.updated", "template": latest_off})
    assert await worker._process_document_event(_document(9, "t-off"))

    assert await _rows(pg_pool) == {"t-own": 2}


@requires_postgres
@pytest.mark.asyncio
async def test_a_running_batch_sync_is_stopped_before_the_rows_go(pg_pool):
    """A batch-sync job decides whether to sync when it starts. One still
    running would write the rows back after they were deleted, so it is
    stopped, and waited for, first."""
    store = _Store(_template("t-own", "ORDER_1612"), _template("t-off", "RETURN_1612"))
    order: list[str] = []

    class _Batch:
        async def stop_template_jobs(self, template_id: str) -> int:
            await asyncio.sleep(0)
            order.append(f"stopped {template_id}")
            return 1

    worker = await _synced(pg_pool, store)
    worker.batch_sync = _Batch()  # type: ignore[assignment]
    real_delete = worker.schema_manager.delete_template_rows

    async def delete(*args, **kwargs):
        order.append("deleted")
        return await real_delete(*args, **kwargs)

    worker.schema_manager.delete_template_rows = delete  # type: ignore[method-assign]
    store.templates["t-off"]["reporting"]["sync_enabled"] = False
    assert await worker._process_template_event(
        {"event_type": "template.updated", "template": store.templates["t-off"]}
    )

    assert order == ["stopped t-off", "deleted"]
