"""An ensure running when its namespace is closed does not refill the cache.

ensure_table_for_template awaits catalog and DDL work between its check of the
namespace (ensure_schema) and storing its answer in the ensured-table cache.
close_namespace evicts the namespace's entries when it commits. An ensure
already past ensure_schema used to store its entry after that eviction, so
every later sync of the template took the cached answer, never reached
ensure_schema again, and kept writing into the closed schema until the drop.
The ensure now counts the namespace's evictions on entry and stores its answer
only if none happened while it ran; it still returns the table to its caller.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from reporting_sync.main import init_postgres_schema
from reporting_sync.schema_manager import NamespaceDeletedError, SchemaManager

from .conftest import requires_postgres

pytestmark = pytest.mark.asyncio

NS = "ns-1550"
TEMPLATE: dict[str, Any] = {
    "template_id": "tpl-1550",
    "value": "person",
    "version": 1,
    "fields": [{"name": "name", "type": "string"}],
    "identity_fields": ["name"],
    "reporting": {"sync_enabled": True},
}
KEY = (NS, "tpl-1550", 1)


def _held_manager(pool: Any) -> tuple[SchemaManager, asyncio.Event, asyncio.Event]:
    """A SchemaManager whose ensure stops in table_exists until released:
    ``reached`` is set when it gets there, ``release`` lets it go on. Without a
    real pool, ensure_schema and the catalog and DDL work are stubbed out."""
    sm = SchemaManager(pool)
    reached, release = asyncio.Event(), asyncio.Event()
    real_table_exists = sm.table_exists

    async def held_table_exists(schema: str, table: str) -> bool:
        reached.set()
        await release.wait()
        return await real_table_exists(schema, table) if pool_is_real(pool) else True

    async def no_change(*_a: Any, **_kw: Any) -> list[str]:
        return []

    sm.table_exists = held_table_exists  # type: ignore[method-assign]
    if not pool_is_real(pool):
        async def schema_ok(namespace: str) -> str:
            return namespace

        sm.ensure_schema = schema_ok  # type: ignore[method-assign]
        sm.update_table_schema = no_change  # type: ignore[method-assign]
        sm._rebuild_views_if_stale = no_change  # type: ignore[method-assign]
    return sm, reached, release


def pool_is_real(pool: Any) -> bool:
    return not isinstance(pool, _NoPool)


class _NoPool:
    """Stands in for a pool the stubbed manager never uses: the cache is keyed
    by the pool's identity only."""


async def test_an_eviction_during_an_ensure_keeps_its_answer_out_of_the_cache():
    sm, reached, release = _held_manager(_NoPool())
    ensure = asyncio.create_task(sm.ensure_table_for_template(NS, TEMPLATE))
    await reached.wait()

    sm._forget_ensured(NS)  # what close_namespace does when it commits
    release.set()

    assert await ensure == f'"{NS}"."doc_person__v1"'  # the caller still gets its table
    assert KEY not in sm._ensured_tables()


async def test_an_ensure_with_no_eviction_is_cached():
    sm, reached, release = _held_manager(_NoPool())
    ensure = asyncio.create_task(sm.ensure_table_for_template(NS, TEMPLATE))
    await reached.wait()
    release.set()

    assert await ensure == f'"{NS}"."doc_person__v1"'
    assert sm._ensured_tables()[KEY] == f'"{NS}"."doc_person__v1"'


async def test_an_eviction_in_another_namespace_does_not_stop_the_cache():
    sm, reached, release = _held_manager(_NoPool())
    ensure = asyncio.create_task(sm.ensure_table_for_template(NS, TEMPLATE))
    await reached.wait()
    sm._forget_ensured("ns-other")
    release.set()

    await ensure
    assert KEY in sm._ensured_tables()


@requires_postgres
async def test_a_close_during_an_ensure_sends_the_next_sync_to_the_refusal(pg_pool):
    """The real close: after it, the next ensure of the template is not answered
    from the cache but reaches ensure_schema, which refuses the closed schema.
    The table exists before the close, as for a template already syncing: a
    first ensure creates it, and its entry is dropped so the held ensure runs
    the catalog checks."""
    await init_postgres_schema(pg_pool)
    setup = SchemaManager(pg_pool)
    await setup.ensure_table_for_template(NS, TEMPLATE)
    setup.forget_ensured_table(NS, TEMPLATE)

    sm, reached, release = _held_manager(pg_pool)
    ensure = asyncio.create_task(sm.ensure_table_for_template(NS, TEMPLATE))
    await reached.wait()

    assert await SchemaManager(pg_pool).close_namespace(NS) is True
    release.set()
    assert await ensure == f'"{NS}"."doc_person__v1"'

    assert KEY not in sm._ensured_tables()
    with pytest.raises(NamespaceDeletedError):
        await SchemaManager(pg_pool).ensure_table_for_template(NS, TEMPLATE)
