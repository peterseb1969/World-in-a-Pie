"""resolve_candidates passes `template_ids` to /lookup/candidates.

The Registry then counts and limits among documents of those templates only,
so a caller narrowing by template sees every bearer of the value.
"""

from __future__ import annotations

import json

import pytest

from wip_auth.registry_client import RegistryClientBase

BASE = "http://registry.test:8001"
URL = f"{BASE}/api/registry/entries/lookup/candidates"
FOUND = {"results": [{"status": "found", "total": 1, "candidates": [{"entry_id": "d1"}]}]}


@pytest.mark.asyncio
async def test_template_ids_reach_the_registry(httpx_mock):
    httpx_mock.add_response(url=URL, json=FOUND)
    client = RegistryClientBase(base_url=BASE, api_key="k")

    answer = await client.resolve_candidates("wip", "documents", "Japan", template_ids=["t1", "t2"])

    sent = json.loads(httpx_mock.get_requests()[0].content)
    assert sent == [{
        "value": "Japan", "limit": 20, "template_ids": ["t1", "t2"],
        "namespace": "wip", "entity_type": "documents",
    }]
    assert answer == ([{"entry_id": "d1"}], 1)


@pytest.mark.asyncio
async def test_without_template_ids_none_is_sent(httpx_mock):
    httpx_mock.add_response(url=URL, json=FOUND)
    client = RegistryClientBase(base_url=BASE, api_key="k")

    await client.resolve_candidates("wip", "documents", "Japan")

    assert "template_ids" not in json.loads(httpx_mock.get_requests()[0].content)[0]
