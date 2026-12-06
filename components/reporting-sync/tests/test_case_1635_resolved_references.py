"""A reference field reaches reporting with the canonical id it resolved to.

A reference field's own column holds the value as submitted, which may be a
synonym or an identity value. Each top-level reference field also gets a
<field>_ref_id column with the resolved id, indexed for joins, and every table
gets a references_json column with the document's whole `references` array, so
array and nested references reach SQL too. A table created before these
columns gains them on its next sync.
"""

from __future__ import annotations

import json

import pytest

from reporting_sync.main import init_postgres_schema
from reporting_sync.models import ReportingConfig
from reporting_sync.schema_manager import SchemaManager
from reporting_sync.transformer import DocumentTransformer

from .conftest import requires_postgres

NS = "rs1635"


def _tpl(value: str, fields: list[dict], template_id: str | None = None) -> dict:
    return {
        "template_id": template_id or f"tpl-{value}", "value": value, "version": 1,
        "fields": fields, "identity_fields": [fields[0]["name"]],
        "reporting": {"sync_enabled": True},
    }


COUNTRY = _tpl("country", [{"name": "name", "type": "string"}])
CITY = _tpl("city", [
    {"name": "name", "type": "string"},
    {"name": "country", "type": "reference"},
])


def _doc(doc_id: str, template: dict, data: dict, references: list | None = None,
         revision: int = 1) -> dict:
    return {
        "document_id": doc_id, "namespace": NS, "template_id": template["template_id"],
        "template_version": 1, "version": revision, "revision": revision,
        "status": "active", "identity_hash": f"h-{doc_id}",
        "created_at": "2026-12-06T10:00:00Z", "data": data,
        "references": references or [],
    }


def _ref(path: str, ref_type: str, lookup: str, resolved: dict) -> dict:
    return {"field_path": path, "reference_type": ref_type, "lookup_value": lookup,
            "version_strategy": "latest", "resolved": resolved}


async def _write(pool, template: dict, doc: dict) -> str:
    """Sync one document as the worker does; the version table's bare name."""
    sm = SchemaManager(pool)
    qualified = await sm.ensure_table_for_template(NS, template, cached=False)
    config = ReportingConfig(**template["reporting"])
    tr = DocumentTransformer(config)
    async with pool.acquire() as conn:
        for row in tr.transform(doc, template):
            sql, params = tr.generate_upsert_sql(qualified, row, config.sync_strategy.value)
            await conn.execute(sql, *params)
    return sm.get_table_name(template["value"], config, 1)


async def _columns(pool, table: str) -> set[str]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = $1 AND table_name = $2", NS, table)
    return {r["column_name"] for r in rows}


async def _indexed_columns(pool, table: str) -> set[str]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT a.attname FROM pg_index i
            JOIN pg_class t ON t.oid = i.indrelid
            JOIN pg_namespace n ON n.oid = t.relnamespace
            JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = ANY(i.indkey)
            WHERE n.nspname = $1 AND t.relname = $2
            """, NS, table)
    return {r["attname"] for r in rows}


ANDORRA = _doc("doc-andorra", COUNTRY, {"name": "Andorra"})
CITY_DOC = _doc(
    "doc-escaldes", CITY, {"name": "Escaldes", "country": "Andorra"},
    [_ref("country", "document", "Andorra", {"document_id": "doc-andorra"})],
)


@requires_postgres
@pytest.mark.asyncio
async def test_a_reference_joins_on_its_resolved_id_through_the_entity_view(pg_pool):
    """The case's join: the submitted spelling does not equal the referent's
    document_id, the resolved id does."""
    await init_postgres_schema(pg_pool)
    await _write(pg_pool, COUNTRY, ANDORRA)
    await _write(pg_pool, CITY, CITY_DOC)
    async with pg_pool.acquire() as conn:
        rows = await conn.fetch(
            f'SELECT ci.name AS city, ci.country, co.name AS country_name '
            f'FROM "{NS}"."doc_city" ci '
            f'JOIN "{NS}"."doc_country" co ON co.document_id = ci.country_ref_id')
        refs = await conn.fetchval(f'SELECT references_json FROM "{NS}"."doc_city"')
    assert [dict(r) for r in rows] == [
        {"city": "Escaldes", "country": "Andorra", "country_name": "Andorra"},
    ]
    assert json.loads(refs) == CITY_DOC["references"]


@requires_postgres
@pytest.mark.asyncio
async def test_the_ref_id_column_and_references_json_are_indexed(pg_pool):
    await init_postgres_schema(pg_pool)
    table = await _write(pg_pool, CITY, CITY_DOC)
    indexed = await _indexed_columns(pg_pool, table)
    assert {"country_ref_id", "references_json"} <= indexed


@requires_postgres
@pytest.mark.asyncio
async def test_every_reference_type_writes_its_id_and_nested_ones_stay_in_the_json(pg_pool):
    """Each reference type's id comes from its own key of `resolved`. An array
    item or a reference inside an object field has no column of its own; it is
    in references_json."""
    await init_postgres_schema(pg_pool)
    tpl = _tpl("mixed", [
        {"name": "title", "type": "string"},
        {"name": "doc", "type": "reference"},
        {"name": "term", "type": "reference"},
        {"name": "vocab", "type": "reference"},
        {"name": "schema", "type": "reference"},
        {"name": "towns", "type": "array", "array_item_type": "reference"},
        {"name": "address", "type": "object"},
    ])
    references = [
        _ref("doc", "document", "Andorra", {"document_id": "doc-1"}),
        _ref("term", "term", "AD", {"term_id": "term-1"}),
        _ref("vocab", "terminology", "COUNTRY", {"terminology_id": "tmy-1"}),
        _ref("schema", "template", "CITY", {"template_id": "tpl-1"}),
        _ref("towns[0]", "document", "Escaldes", {"document_id": "doc-2"}),
        _ref("address.country", "document", "Andorra", {"document_id": "doc-1"}),
    ]
    doc = _doc("doc-mixed", tpl, {
        "title": "t", "doc": "Andorra", "term": "AD", "vocab": "COUNTRY",
        "schema": "CITY", "towns": ["Escaldes"], "address": {"country": "Andorra"},
    }, references)
    table = await _write(pg_pool, tpl, doc)
    async with pg_pool.acquire() as conn:
        row = await conn.fetchrow(f'SELECT * FROM "{NS}"."{table}"')
    assert (row["doc_ref_id"], row["term_ref_id"], row["vocab_ref_id"], row["schema_ref_id"]) == (
        "doc-1", "term-1", "tmy-1", "tpl-1")
    assert not {c for c in await _columns(pg_pool, table) if c.startswith(("towns_", "address_"))}
    assert json.loads(row["references_json"]) == references


@requires_postgres
@pytest.mark.asyncio
async def test_a_row_rewritten_without_the_resolution_drops_the_old_id(pg_pool):
    await init_postgres_schema(pg_pool)
    table = await _write(pg_pool, CITY, CITY_DOC)
    await _write(pg_pool, CITY, _doc(
        "doc-escaldes", CITY, {"name": "Escaldes"}, revision=2))
    async with pg_pool.acquire() as conn:
        ref_id = await conn.fetchval(f'SELECT country_ref_id FROM "{NS}"."{table}"')
    assert ref_id is None


@requires_postgres
@pytest.mark.asyncio
async def test_a_table_created_before_the_columns_gains_them_on_its_next_sync(pg_pool):
    """Tables made before this change have neither column: the next sync adds
    both, with their indexes, and the entity view is rebuilt to show them."""
    await init_postgres_schema(pg_pool)
    table = await _write(pg_pool, CITY, _doc("doc-old", CITY, {"name": "Old"}))
    async with pg_pool.acquire() as conn:
        await conn.execute(f'DROP VIEW IF EXISTS "{NS}"."doc_city" CASCADE')
        await conn.execute(f'DROP VIEW IF EXISTS "{NS}"."doc_city__entities" CASCADE')
        await conn.execute(
            f'ALTER TABLE "{NS}"."{table}" DROP COLUMN references_json, '
            f'DROP COLUMN country_ref_id')
    assert not {"references_json", "country_ref_id"} & await _columns(pg_pool, table)

    await _write(pg_pool, COUNTRY, ANDORRA)
    await _write(pg_pool, CITY, CITY_DOC)

    assert {"references_json", "country_ref_id"} <= await _columns(pg_pool, table)
    assert {"references_json", "country_ref_id"} <= await _indexed_columns(pg_pool, table)
    async with pg_pool.acquire() as conn:
        joined = await conn.fetchval(
            f'SELECT count(*) FROM "{NS}"."doc_city" ci '
            f'JOIN "{NS}"."doc_country" co ON co.document_id = ci.country_ref_id')
    assert joined == 1


@requires_postgres
@pytest.mark.asyncio
async def test_a_term_typed_reference_field_lands_with_its_term_id(pg_pool):
    """Document-store writes a term-typed reference to `references` and, as
    for a term field, to `term_references`. The row carries the term id in
    <field>_ref_id; it has no <field>_term_id column to write."""
    await init_postgres_schema(pg_pool)
    tpl = _tpl("tagged", [
        {"name": "title", "type": "string"},
        {"name": "country", "type": "reference", "reference_type": "term"},
    ])
    doc = {
        **_doc("doc-tagged", tpl, {"title": "t", "country": "AD"},
               [_ref("country", "term", "AD", {"term_id": "term-ad"})]),
        "term_references": [
            {"field_path": "country", "term_id": "term-ad", "terminology_ref": "COUNTRY"},
        ],
    }
    table = await _write(pg_pool, tpl, doc)
    async with pg_pool.acquire() as conn:
        row = await conn.fetchrow(f'SELECT country, country_ref_id FROM "{NS}"."{table}"')
    assert dict(row) == {"country": "AD", "country_ref_id": "term-ad"}
