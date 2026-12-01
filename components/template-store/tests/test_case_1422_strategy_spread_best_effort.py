"""CASE-1422 — the sync_strategy spread is best-effort, never the write's undo.

The spread to the template's other versions runs after the write that set the
strategy has landed. A failure there used to answer the caller with an error for
a write that had happened, and drop TEMPLATE_UPDATED, leaving the versions
disagreeing with nothing said about it. Now:

- the write answers as itself (updated, with its event published) and the failed
  spread is a warning naming the versions left behind;
- the spread is idempotent, so a later write naming the strategy realigns them,
  and a repeat of the stored config repairs silently-unchanged versions by
  saying so;
- a spread that succeeds adds no warning.
"""

from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from template_store.models.template import Template
from template_store.services.document_store_client import set_document_store_client
from template_store.services.nats_client import EventType

from .test_case_711_guardrails import TEMPLATES, _payload, _post, _StubDocStore

CODE = {"name": "code", "label": "Code", "type": "string", "mandatory": True}
NOTE = {"name": "note", "label": "Note", "type": "string", "mandatory": False}

_SPREAD_DOWN = RuntimeError("the store refused the update")


@pytest.fixture(autouse=True)
def _doc_store():
    set_document_store_client(_StubDocStore(stats={
        "total_live_docs": 0, "docs_per_version": {}, "field_nonempty_counts": {},
    }))
    yield
    set_document_store_client(None)


async def _strategies(template_id: str) -> dict[int, str]:
    rows = await Template.find({"template_id": template_id}).to_list()
    return {t.version: (t.reporting.sync_strategy if t.reporting else "latest_only") for t in rows}


async def _two_versions(client: AsyncClient, auth_headers: dict, value: str) -> str:
    result = await _post(client, auth_headers, [
        _payload(value, fields=[CODE], reporting={"sync_strategy": "all_versions"}),
        _payload(value, fields=[CODE, NOTE], reporting={"sync_strategy": "all_versions"}),
    ])
    return result["results"][0]["id"]


@pytest.mark.asyncio
async def test_a_failed_spread_reports_the_write_that_landed(client: AsyncClient, auth_headers: dict):
    tid = await _two_versions(client, auth_headers, "SPREAD1_1422")

    with (
        patch("template_store.services.template_service.TemplateService._one_sync_strategy",
              new=AsyncMock(side_effect=_SPREAD_DOWN)),
        patch("template_store.services.template_service.publish_template_event",
              new=AsyncMock()),
    ):
        resp = await client.put(TEMPLATES, headers=auth_headers, json=[
            {"template_id": tid, "reporting": {"sync_strategy": "latest_only"}},
        ])

    assert resp.status_code == 200, resp.text
    item = resp.json()["results"][0]
    assert item["status"] == "updated", item
    assert not item.get("error_code"), item
    assert [w for w in item["warnings"] if "could not be propagated" in w], item
    # The in-place change stands; only the sibling is left behind.
    assert await _strategies(tid) == {1: "all_versions", 2: "latest_only"}


@pytest.mark.asyncio
async def test_a_failed_spread_still_publishes_the_update_event(client: AsyncClient, auth_headers: dict):
    tid = await _two_versions(client, auth_headers, "SPREAD2_1422")

    with (
        patch("template_store.services.template_service.TemplateService._one_sync_strategy",
              new=AsyncMock(side_effect=_SPREAD_DOWN)),
        patch("template_store.services.template_service.publish_template_event",
              new=AsyncMock()) as publish,
    ):
        await client.put(TEMPLATES, headers=auth_headers, json=[
            {"template_id": tid, "reporting": {"sync_strategy": "latest_only"}},
        ])

    publish.assert_awaited_once()
    assert publish.await_args.args[0] == EventType.TEMPLATE_UPDATED
    assert publish.await_args.args[1]["version"] == 2


@pytest.mark.asyncio
async def test_a_failed_spread_on_a_new_version_still_versions_and_publishes(
    client: AsyncClient, auth_headers: dict,
):
    first = (await _post(client, auth_headers, [_payload("SPREAD3_1422", fields=[CODE])]))["results"][0]

    with (
        patch("template_store.services.template_service.TemplateService._one_sync_strategy",
              new=AsyncMock(side_effect=_SPREAD_DOWN)),
        patch("template_store.services.template_service.publish_template_event",
              new=AsyncMock()) as publish,
    ):
        result = await _post(client, auth_headers, [
            _payload("SPREAD3_1422", fields=[CODE, NOTE], reporting={"sync_strategy": "all_versions"}),
        ])

    item = result["results"][0]
    assert item["status"] == "updated", item
    assert item["is_new_version"] is True
    assert [w for w in item["warnings"] if "could not be propagated" in w], item
    assert publish.await_args.args[0] == EventType.TEMPLATE_UPDATED
    assert await _strategies(first["id"]) == {1: "latest_only", 2: "all_versions"}


@pytest.mark.asyncio
async def test_a_later_write_naming_the_strategy_realigns_the_left_behind_version(
    client: AsyncClient, auth_headers: dict,
):
    tid = await _two_versions(client, auth_headers, "SPREAD4_1422")
    with patch("template_store.services.template_service.TemplateService._one_sync_strategy",
               new=AsyncMock(side_effect=_SPREAD_DOWN)):
        await client.put(TEMPLATES, headers=auth_headers, json=[
            {"template_id": tid, "reporting": {"sync_strategy": "latest_only"}},
        ])
    assert await _strategies(tid) == {1: "all_versions", 2: "latest_only"}

    # The same write again: nothing to change on v2, but the strategy is still
    # enforced for the template, and the answer names what it aligned.
    resp = await client.put(TEMPLATES, headers=auth_headers, json=[
        {"template_id": tid, "reporting": {"sync_strategy": "latest_only"}},
    ])

    item = resp.json()["results"][0]
    assert item["status"] == "unchanged", item
    assert [w for w in item["warnings"] if "was applied to 1 other version" in w], item
    assert await _strategies(tid) == {1: "latest_only", 2: "latest_only"}


@pytest.mark.asyncio
async def test_a_spread_that_succeeds_says_nothing(client: AsyncClient, auth_headers: dict):
    tid = await _two_versions(client, auth_headers, "SPREAD5_1422")
    assert await _strategies(tid) == {1: "all_versions", 2: "all_versions"}

    result = await _post(client, auth_headers, [
        _payload("SPREAD5_1422", fields=[CODE, NOTE, {**NOTE, "name": "extra"}],
                 reporting={"sync_strategy": "latest_only"}),
    ])
    assert not result["results"][0].get("warnings"), result["results"][0]

    # A repeat of the stored config on an aligned template stays silent too.
    resp = await client.put(TEMPLATES, headers=auth_headers, json=[
        {"template_id": tid, "reporting": {"sync_strategy": "latest_only"}},
    ])
    item = resp.json()["results"][0]
    assert item["status"] == "unchanged", item
    assert not item.get("warnings"), item
