"""A template's references in array fields, long table names' indexes, and the
references view against the Registry's per-id read.

- A template's forward /references reported a field's terminology_ref and
  template_ref only; an array field's array_terminology_ref and
  array_template_ref were never reported, though the referenced-by side reads
  them.
- Index names were ``<table>_<suffix>`` with no length check. PostgreSQL cuts a
  name at 63 bytes, so on a long version table several index names cut to the
  same name and ``CREATE INDEX IF NOT EXISTS`` skipped all but the first, the
  partial unique identity index among them.
- The references view places a target the Registry's bulk lookup failed on
  with a read of its own: a 404 there is "no entry" (the reference reads as
  broken, 200), an unanswered read is a 503.
"""

from __future__ import annotations

import os
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from reporting_sync import search_service
from reporting_sync.main import app, state
from reporting_sync.schema_manager import SchemaManager, index_name
from reporting_sync.search_service import (
    EntityDetails,
    EntityReference,
    EntityReferencesResponse,
    SearchService,
)

from .conftest import requires_postgres

P = "/api/reporting-sync"
ADMIN = os.environ["WIP_AUTH_LEGACY_API_KEY"]


def _route(monkeypatch: pytest.MonkeyPatch, answers: dict[str, httpx.Response]) -> list[str]:
    """Every httpx client the search service opens answers from ``answers``
    (keyed by path); returns the paths asked, in order."""
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return answers.get(request.url.path, httpx.Response(404))

    real = httpx.AsyncClient

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(search_service.httpx, "AsyncClient", client)
    return asked


# =========================================================================
# Forward /references reads the array reference slots
# =========================================================================

TPL = "/api/template-store/templates/"
TERMINOLOGY = "/api/def-store/terminologies/"


@pytest.mark.asyncio
async def test_array_fields_references_are_reported(monkeypatch):
    template = {
        "template_id": "tpl-1", "value": "ORDER", "namespace": "ns-a", "status": "active",
        "fields": [
            {"name": "status", "type": "term", "terminology_ref": "term-status"},
            {"name": "tags", "type": "array", "array_item_type": "term",
             "array_terminology_ref": "term-tags"},
            {"name": "lines", "type": "array", "array_item_type": "object",
             "array_template_ref": "tpl-line"},
            {"name": "address", "type": "object", "template_ref": "tpl-gone"},
        ],
    }
    _route(monkeypatch, {
        TPL + "tpl-1": httpx.Response(200, json=template),
        TERMINOLOGY + "term-status": httpx.Response(200, json={
            "terminology_id": "term-status", "value": "STATUS", "status": "active"}),
        TERMINOLOGY + "term-tags": httpx.Response(200, json={
            "terminology_id": "term-tags", "value": "TAGS", "label": "Tags",
            "status": "inactive"}),
        TPL + "tpl-line": httpx.Response(200, json={
            "template_id": "tpl-line", "value": "LINE", "label": "Line", "status": "active"}),
    })

    entity = (await SearchService()._get_template_references("tpl-1")).entity
    assert entity is not None
    by_path = {r.field_path: r for r in entity.references}
    assert set(by_path) == {
        "fields.status.terminology_ref",
        "fields.tags.array_terminology_ref",
        "fields.lines.array_template_ref",
        "fields.address.template_ref",
    }
    tags = by_path["fields.tags.array_terminology_ref"]
    assert (tags.ref_type, tags.ref_id, tags.ref_value, tags.status) == (
        "terminology", "term-tags", "TAGS", "inactive")
    lines = by_path["fields.lines.array_template_ref"]
    assert (lines.ref_type, lines.ref_id, lines.status) == ("template", "tpl-line", "valid")
    assert by_path["fields.address.template_ref"].status == "broken"
    assert (entity.valid_refs, entity.inactive_refs, entity.broken_refs) == (2, 1, 1)


# =========================================================================
# Index names fit PostgreSQL's limit
# =========================================================================


def test_a_short_name_is_unchanged():
    assert index_name("doc_person__v1", "ns_status_idx") == "doc_person__v1_ns_status_idx"


def test_long_names_fit_and_stay_distinct():
    table = "doc_" + "x" * 51 + "__v1"  # 59 bytes: a 51-byte value at v1
    suffixes = ["namespace_idx", "ns_template_id_idx", "ns_status_idx",
                "ns_identity_hash_idx", "term_refs_idx", "ns_created_at_idx",
                "ns_active_identity_idx", "source_ref_id_idx", "target_ref_id_idx"]
    names = [index_name(table, s) for s in suffixes]
    assert all(len(n.encode()) <= 63 for n in names)
    assert len(set(names)) == len(names)
    assert index_name(table, "ns_status_idx") == index_name(table, "ns_status_idx")


def test_a_multibyte_cut_stays_valid_utf8():
    table = "doc_" + "é" * 27 + "__v1"  # 62 bytes
    name = index_name(table, "ns_status_idx")
    assert len(name.encode()) <= 63
    name.encode().decode()  # no split character


@requires_postgres
@pytest.mark.asyncio
async def test_a_long_version_table_gets_every_index(pg_pool):
    from reporting_sync.main import init_postgres_schema

    await init_postgres_schema(pg_pool)
    sm = SchemaManager(pg_pool)
    # The longest value template-store accepts: base doc_<value> is 59 bytes,
    # the v1 table 63, so every <table>_<suffix> index name passes the limit.
    value = "L" * 55
    template = {
        "template_id": "tpl-long", "value": value, "version": 1,
        "fields": [{"name": "name", "type": "string"}],
        "identity_fields": ["name"], "reporting": {"sync_enabled": True},
    }
    ns = "ns-1551"
    await sm.ensure_table_for_template(ns, template)
    table = f"doc_{value.lower()}__v1"
    async with pg_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = $1 AND tablename = $2",
            ns, table,
        )
    names = {r["indexname"] for r in rows}
    for suffix in ("namespace_idx", "ns_template_id_idx", "ns_status_idx",
                   "ns_identity_hash_idx", "term_refs_idx", "ns_created_at_idx",
                   "ns_active_identity_idx"):
        assert index_name(table, suffix) in names, suffix
    unique = [r for r in rows if r["indexname"] == index_name(table, "ns_active_identity_idx")]
    assert "UNIQUE" in unique[0]["indexdef"]

    # The catch-up path finds the term-refs index it would otherwise re-create.
    qualified = f'"{ns}"."{table}"'
    async with pg_pool.acquire() as conn:
        assert await sm._ensure_term_refs_index(
            conn, ns, table, qualified, {"term_references_json"},
        ) == []

    # A table created before index_name has its index under another name
    # (shorter tables: the name PostgreSQL cut): the catch-up finds it by its
    # column and adds no second one.
    sm._term_refs_index_checked.clear()
    legacy = "legacy_term_refs_idx"
    async with pg_pool.acquire() as conn:
        await conn.execute(f'DROP INDEX "{ns}"."{index_name(table, "term_refs_idx")}"')
        await conn.execute(
            f'CREATE INDEX "{legacy}" ON {qualified} USING GIN (term_references_json jsonb_path_ops)'
        )
        assert await sm._ensure_term_refs_index(
            conn, ns, table, qualified, {"term_references_json"},
        ) == []
        gin = await conn.fetchval(
            "SELECT count(*) FROM pg_indexes WHERE schemaname = $1 AND tablename = $2"
            " AND indexdef LIKE '%USING gin (term_references_json%'",
            ns, table,
        )
    assert gin == 1


# =========================================================================
# The references view and the Registry's per-id read
# =========================================================================


class _OneReference:
    async def get_entity_references(self, entity_type: str, entity_id: str) -> EntityReferencesResponse:
        return EntityReferencesResponse(entity=EntityDetails(
            entity_type=entity_type, entity_id=entity_id, namespace="ns-a",
            references=[EntityReference(
                ref_type="template", ref_id="tpl-x", ref_value="X", ref_label="X",
                status="valid",
            )],
            valid_refs=1,
        ))


async def _view_with_registry(monkeypatch, per_id: httpx.Response) -> httpx.Response:
    """The view for an entity with one reference, which the Registry's bulk
    lookup answers with an error item and its per-id read with ``per_id``."""
    from wip_auth.registry_client import RegistryClientBase

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/registry/entries/lookup/by-id":
            return httpx.Response(200, json={"results": [
                {"index": 0, "status": "error", "error": "lookup failed"},
            ]})
        assert request.url.path == "/api/registry/entries/tpl-x"
        return per_id

    def make_client(self, timeout: float | None = None) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url, transport=httpx.MockTransport(handler),
        )

    monkeypatch.setattr(RegistryClientBase, "_make_client", make_client)
    monkeypatch.setattr(state, "search_service", _OneReference())
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test",
                           headers={"X-API-Key": ADMIN}) as c:
        return await c.get(f"{P}/entity/document/doc-1/references")


@pytest.mark.asyncio
async def test_a_target_the_per_id_read_finds_is_kept(monkeypatch):
    r = await _view_with_registry(
        monkeypatch, httpx.Response(200, json={"entry_id": "tpl-x", "namespace": "ns-a"}))
    assert r.status_code == 200, r.text
    assert r.json()["entity"]["references"][0]["status"] == "valid"


@pytest.mark.asyncio
async def test_a_target_with_no_entry_reads_as_broken(monkeypatch):
    r = await _view_with_registry(monkeypatch, httpx.Response(404))
    assert r.status_code == 200, r.text
    ref = r.json()["entity"]["references"][0]
    assert (ref["status"], ref["ref_label"]) == ("broken", None)


@pytest.mark.asyncio
async def test_an_unanswered_per_id_read_is_a_503(monkeypatch):
    r = await _view_with_registry(monkeypatch, httpx.Response(500))
    assert r.status_code == 503, r.text
