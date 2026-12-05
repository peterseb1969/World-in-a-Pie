"""A Registry refusal on a write's reference gate answers per item, never as a
500 or an internal error.

The isolation gates raise RegistryError when the Registry refuses the read
they need (a 4xx, or a row refusing the item). The write handlers answer that
refusal per item as registry_error with no details.rule — the outage's rule is
registry_unavailable — and a bulk keeps the other items' results. Without the
handler the refusal escaped as a 500 (create, bulk) or an internal_error
(PATCH).

The injection is the gate's Registry read refusing: the reference validator's
Registry raises RegistryError, so the gate every write passes raises the
refusal.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient

from document_store.services.reference_validator import get_reference_validator
from wip_auth.registry_client import RegistryError


class _RefusingRegistry:
    """A Registry that refuses the reads the reference gates make."""

    async def get_namespace(self, namespace):
        raise RegistryError("Registry refused the namespace read: 403 - no access")

    async def lookup_entry_namespaces(self, entity_ids, raise_on_error=False):
        raise RegistryError("Registry refused the namespace read: 403 - no access")


def _refuse_the_gate_reads(monkeypatch) -> None:
    """Make the reference validator's Registry reads refuse. The validator
    caches a namespace's settings, so the cache is cleared: a cached answer
    would skip the refusing read."""
    validator = get_reference_validator()
    monkeypatch.setattr(validator, "_registry", _RefusingRegistry())
    validator._namespace_cache.clear()


async def _post(client: AsyncClient, headers: dict, items: list[dict]):
    payload = [{"namespace": "wip", **item} for item in items]
    return await client.post("/api/document-store/documents", headers=headers, json=payload)


async def _create(client: AsyncClient, headers: dict, item: dict) -> dict:
    resp = await _post(client, headers, [item])
    assert resp.status_code == 200, resp.text
    result = resp.json()["results"][0]
    assert result["status"] == "created", resp.text
    return result


def _is_a_registry_refusal(item: dict) -> bool:
    """The item is answered as a Registry refusal: registry_error, and no
    outage rule (the outage carries details.rule registry_unavailable)."""
    return (
        item.get("status") == "error"
        and item.get("error_code") == "registry_error"
        and not (item.get("details") or {}).get("rule")
    )


@pytest.mark.asyncio
async def test_a_single_create_whose_gate_is_refused_answers_per_item(
    client: AsyncClient, auth_headers: dict, monkeypatch,
):
    title = f"Target-{uuid.uuid4().hex}"
    await _create(client, auth_headers, {"template_id": "CHAPTER_Q", "data": {"title": title}})

    _refuse_the_gate_reads(monkeypatch)
    resp = await _post(client, auth_headers, [{
        "template_id": "HOLDER_Q",
        "data": {"name": f"Holder-{uuid.uuid4().hex}", "ref": {"title": title}},
    }])
    assert resp.status_code == 200, resp.text
    assert _is_a_registry_refusal(resp.json()["results"][0]), resp.text


@pytest.mark.asyncio
async def test_a_bulk_whose_gate_is_refused_keeps_the_other_items(
    client: AsyncClient, auth_headers: dict, monkeypatch,
):
    title = f"Target-{uuid.uuid4().hex}"
    await _create(client, auth_headers, {"template_id": "CHAPTER_Q", "data": {"title": title}})

    _refuse_the_gate_reads(monkeypatch)
    resp = await _post(client, auth_headers, [
        {"template_id": "HOLDER_Q",
         "data": {"name": f"Holder-{uuid.uuid4().hex}", "ref": {"title": title}}},
        {"template_id": "CHAPTER_Q", "data": {"title": f"Other-{uuid.uuid4().hex}"}},
    ])
    assert resp.status_code == 200, resp.text
    results = resp.json()["results"]
    assert len(results) == 2, resp.text
    refusals = [r for r in results if _is_a_registry_refusal(r)]
    assert len(refusals) == 1, resp.text
    others = [r for r in results if r is not refusals[0]]
    assert others[0]["status"] == "created", resp.text


@pytest.mark.asyncio
async def test_a_patch_whose_gate_is_refused_answers_per_item(
    client: AsyncClient, auth_headers: dict, monkeypatch,
):
    title = f"Target-{uuid.uuid4().hex}"
    await _create(client, auth_headers, {"template_id": "CHAPTER_Q", "data": {"title": title}})
    holder = await _create(client, auth_headers, {
        "template_id": "HOLDER_Q", "data": {"name": f"Holder-{uuid.uuid4().hex}"},
    })

    _refuse_the_gate_reads(monkeypatch)
    resp = await client.patch(
        "/api/document-store/documents", headers=auth_headers,
        json=[{"document_id": holder["document_id"], "patch": {"ref": {"title": title}}}],
    )
    assert resp.status_code == 200, resp.text
    assert _is_a_registry_refusal(resp.json()["results"][0]), resp.text
