"""/lookup/candidates narrows by template before it counts and limits.

A value carried by many documents of other templates (each document of a
template whose identity includes it registers it in its identity synonym)
used to push the one document a reference wants out of the capped list, or
leave the answer truncated. With `template_ids`, only documents of those
templates match, so `total` and `limit` apply among them.
"""

import pytest
from httpx import AsyncClient

NS = "default"


async def _post(client, auth_headers, path, body) -> dict:
    r = await client.post(f"/api/registry{path}", json=body, headers=auth_headers)
    assert r.status_code == 200, r.text
    return r.json()


async def _doc(client, auth_headers, template: str, **identity) -> str:
    data = await _post(client, auth_headers, "/entries/register", [{
        "namespace": NS, "entity_type": "documents",
        "composite_key": {"ns": NS, "template_id": f"TPL-{template}"},
        "identity_values": identity,
        "synonym_values": {"@template": template, **identity},
    }])
    result = data["results"][0]
    assert result["status"] == "created", result
    return result["registry_id"]


async def _candidates(client, auth_headers, value: str, **filters) -> dict:
    data = await _post(client, auth_headers, "/entries/lookup/candidates", [{
        "value": value, "namespace": NS, "entity_type": "documents", **filters,
    }])
    return data["results"][0]


@pytest.mark.asyncio
async def test_the_filter_applies_before_the_count_and_the_limit(client: AsyncClient, auth_headers: dict):
    for i in range(21):
        await _doc(client, auth_headers, "SALE", country="Japan", product=f"P{i}")
    country = await _doc(client, auth_headers, "COUNTRY", name="Japan")

    unfiltered = await _candidates(client, auth_headers, "Japan", limit=20)
    filtered = await _candidates(client, auth_headers, "Japan", limit=20, template_ids=["TPL-COUNTRY"])

    assert unfiltered["total"] == 22 and unfiltered["truncated"] is True
    assert country not in [c["entry_id"] for c in unfiltered["candidates"]]
    assert filtered["status"] == "found"
    assert filtered["total"] == 1 and filtered["truncated"] is False
    assert [c["entry_id"] for c in filtered["candidates"]] == [country]


@pytest.mark.asyncio
async def test_no_document_of_the_templates_is_not_found(client: AsyncClient, auth_headers: dict):
    await _doc(client, auth_headers, "SALE", country="Peru", product="P")

    found = await _candidates(client, auth_headers, "Peru", template_ids=["TPL-COUNTRY"])

    assert found["status"] == "not_found" and found["total"] == 0


@pytest.mark.asyncio
async def test_an_entry_id_is_answered_unfiltered(client: AsyncClient, auth_headers: dict):
    sale = await _doc(client, auth_headers, "SALE", country="Chile", product="P")

    found = await _candidates(client, auth_headers, sale, template_ids=["TPL-COUNTRY"])

    assert found["status"] == "found"
    assert [c["entry_id"] for c in found["candidates"]] == [sale]
