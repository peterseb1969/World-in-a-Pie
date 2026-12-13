"""CASE-1660 — parity counts each template's own rows in a shared table.

Two templates of one namespace share a reporting table (one table_name) and
both sync, so the table holds rows of each. Parity gives each template its own
row; its expected count is that template's live documents, and its actual
count must be that template's rows, not every row in the table.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from reporting_sync.main import init_postgres_schema
from reporting_sync.parity import NamespaceParityResult, UnclaimedRows, check_namespace_parity
from reporting_sync.parity_monitor import _gaps
from reporting_sync.schema_manager import SchemaManager

from .conftest import requires_postgres
from .test_case_689_parity import _patch_http
from .test_case_1612_sync_off_deletes_rows import (
    NS,
    TABLE,
    _document,
    _rows,
    _Store,
    _template,
    _worker,
)


async def _parity(pg_pool, store: _Store, live: dict[str, int]):
    """Parity with document-store answering each template's live total."""
    p_t, p_d = _patch_http(list(store.templates.values()))
    totals = AsyncMock(side_effect=lambda template_id, namespace: live[template_id])
    with p_t, p_d, patch("reporting_sync.parity._expected_document_total", new=totals):
        return await check_namespace_parity(pg_pool, NS, include_counts=True)


def _counts(result) -> dict[str, tuple[int | None, int | None, bool | None]]:
    return {
        r.template_value: (r.expected_documents, r.actual_rows, r.counts_match)
        for r in result.templates
    }


async def _synced(pg_pool, store: _Store):
    await init_postgres_schema(pg_pool)
    worker = _worker(pg_pool, store)
    for n in range(2):
        assert await worker._process_document_event(_document(n, "t-a"))
    for n in range(2, 5):
        assert await worker._process_document_event(_document(n, "t-b"))
    assert await _rows(pg_pool) == {"t-a": 2, "t-b": 3}
    return worker


@requires_postgres
@pytest.mark.asyncio
async def test_each_template_sharing_a_table_is_counted_by_its_own_rows(pg_pool):
    store = _Store(_template("t-a", "ORDER_1660"), _template("t-b", "RETURN_1660"))
    await _synced(pg_pool, store)

    result = await _parity(pg_pool, store, {"t-a": 2, "t-b": 3})

    assert _counts(result) == {"ORDER_1660": (2, 2, True), "RETURN_1660": (3, 3, True)}
    assert result.count_mismatches == 0
    # The second template adopted a table the first created, with nothing to
    # add: it still has its bookkeeping row, so the verdict is clean.
    assert result.reasons == []
    assert result.verdict == "verified"


@requires_postgres
@pytest.mark.asyncio
async def test_a_missing_row_shows_on_its_own_template_only(pg_pool):
    # One of A's documents never reached the table: A reads short, B stays
    # clean. Unfiltered, both rows read the table's 5 and both mismatch.
    store = _Store(_template("t-a", "ORDER_1660"), _template("t-b", "RETURN_1660"))
    await _synced(pg_pool, store)

    result = await _parity(pg_pool, store, {"t-a": 3, "t-b": 3})

    assert _counts(result) == {"ORDER_1660": (3, 2, False), "RETURN_1660": (3, 3, True)}
    assert result.count_mismatches == 1


@requires_postgres
@pytest.mark.asyncio
async def test_turning_one_off_leaves_the_others_rows_and_count(pg_pool):
    store = _Store(_template("t-a", "ORDER_1660"), _template("t-b", "RETURN_1660"))
    worker = await _synced(pg_pool, store)

    store.templates["t-a"]["reporting"]["sync_enabled"] = False
    assert await worker._process_template_event(
        {"event_type": "template.updated", "template": store.templates["t-a"]}
    )
    assert await _rows(pg_pool) == {"t-b": 3}

    result = await _parity(pg_pool, store, {"t-a": 2, "t-b": 3})
    assert _counts(result) == {"RETURN_1660": (3, 3, True)}
    assert result.templates_skipped_sync_disabled == 1
    assert result.unclaimed_rows == []


@requires_postgres
@pytest.mark.asyncio
async def test_rows_of_a_template_that_is_gone_are_named_as_unclaimed(pg_pool):
    # B's rows stay in the table after B is no longer among the namespace's
    # templates: A's count is still its own, and B's rows are named on the
    # table, failing the verdict.
    store = _Store(_template("t-a", "ORDER_1660"), _template("t-b", "RETURN_1660"))
    await _synced(pg_pool, store)
    del store.templates["t-b"]

    result = await _parity(pg_pool, store, {"t-a": 2})

    assert _counts(result) == {"ORDER_1660": (2, 2, True)}
    assert [(u.table, u.rows) for u in result.unclaimed_rows] == [(TABLE, 3)]
    assert result.verdict == "failed"
    assert [(r.kind, r.name, r.issue, r.actual) for r in result.reasons] == [
        ("table", TABLE, "unclaimed_rows", 3)
    ]


def test_the_monitor_leaves_unclaimed_rows_to_an_operator():
    result = NamespaceParityResult(
        namespace=NS, schema_name=NS, schema_present=True, table_count=1,
        unclaimed_rows=[UnclaimedRows(table=TABLE, rows=3)],
    )
    repairable, operator = _gaps(result)
    assert repairable == set()
    assert operator == {f"unclaimed_rows:{TABLE}"}


@requires_postgres
@pytest.mark.asyncio
async def test_a_table_that_cannot_be_checked_leaves_the_verdict_open(pg_pool, monkeypatch):
    # The unclaimed-row check failing must not read as "no unclaimed rows".
    store = _Store(_template("t-a", "ORDER_1660"), _template("t-b", "RETURN_1660"))
    await _synced(pg_pool, store)
    calls = {"n": 0}
    real = SchemaManager.list_version_tables

    async def fail_last(self, *a, **k):
        calls["n"] += 1
        if calls["n"] > 2:  # the two template rows read first, then this check
            raise RuntimeError("catalog read failed")
        return await real(self, *a, **k)

    monkeypatch.setattr(SchemaManager, "list_version_tables", fail_last)
    result = await _parity(pg_pool, store, {"t-a": 2, "t-b": 3})

    assert [(u.table, u.rows, u.error) for u in result.unclaimed_rows] == [
        (TABLE, None, "catalog read failed")
    ]
    assert result.verdict == "unverified"
    assert [(r.issue, r.name) for r in result.reasons] == [("check_failed", TABLE)]
    assert _gaps(result)[1] == {f"check_failed:{TABLE}"}
