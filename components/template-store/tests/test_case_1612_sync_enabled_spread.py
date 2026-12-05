"""CASE-1612 — sync_enabled is one value per template, like sync_strategy.

Reporting-sync reads whether a template syncs from its latest version, and
turning sync off deletes the rows the template synced. A version still saying
"on" would write them back, so a write that sets sync_enabled — in place on one
version, or on a new version — sets it on every version of the template.
"""

import pytest
from httpx import AsyncClient

from template_store.models.template import Template
from template_store.services.document_store_client import set_document_store_client

from .test_case_711_guardrails import TEMPLATES, _payload, _post, _StubDocStore

CODE = {"name": "code", "label": "Code", "type": "string", "mandatory": True}
NOTE = {"name": "note", "label": "Note", "type": "string", "mandatory": False}


@pytest.fixture(autouse=True)
def _doc_store():
    set_document_store_client(_StubDocStore(stats={
        "total_live_docs": 0, "docs_per_version": {}, "field_nonempty_counts": {},
    }))
    yield
    set_document_store_client(None)


async def _enabled(template_id: str) -> dict[int, bool]:
    rows = await Template.find({"template_id": template_id}).to_list()
    return {t.version: (t.reporting.sync_enabled if t.reporting else True) for t in rows}


async def _two_versions(client: AsyncClient, auth_headers: dict, value: str) -> str:
    result = await _post(client, auth_headers, [
        _payload(value, fields=[CODE]),
        _payload(value, fields=[CODE, NOTE]),
    ])
    return result["results"][0]["id"]


@pytest.mark.asyncio
async def test_turning_sync_off_in_place_turns_it_off_on_every_version(
    client: AsyncClient, auth_headers: dict,
):
    tid = await _two_versions(client, auth_headers, "SYNCOFF1_1612")
    assert await _enabled(tid) == {1: True, 2: True}

    resp = await client.put(TEMPLATES, headers=auth_headers, json=[
        {"template_id": tid, "reporting": {"sync_enabled": False}},
    ])

    assert resp.status_code == 200, resp.text
    assert resp.json()["results"][0]["status"] == "updated", resp.text
    assert await _enabled(tid) == {1: False, 2: False}


@pytest.mark.asyncio
async def test_a_new_version_that_turns_sync_off_turns_it_off_on_the_older_ones(
    client: AsyncClient, auth_headers: dict,
):
    first = (await _post(client, auth_headers, [_payload("SYNCOFF2_1612", fields=[CODE])]))
    tid = first["results"][0]["id"]

    result = await _post(client, auth_headers, [
        _payload("SYNCOFF2_1612", fields=[CODE, NOTE], reporting={"sync_enabled": False}),
    ])

    assert result["results"][0]["is_new_version"] is True, result
    assert await _enabled(tid) == {1: False, 2: False}


@pytest.mark.asyncio
async def test_turning_sync_on_again_turns_it_on_everywhere(client: AsyncClient, auth_headers: dict):
    tid = await _two_versions(client, auth_headers, "SYNCOFF3_1612")
    await client.put(TEMPLATES, headers=auth_headers, json=[
        {"template_id": tid, "reporting": {"sync_enabled": False}},
    ])
    assert await _enabled(tid) == {1: False, 2: False}

    await client.put(TEMPLATES, headers=auth_headers, json=[
        {"template_id": tid, "reporting": {"sync_enabled": True}},
    ])

    assert await _enabled(tid) == {1: True, 2: True}
