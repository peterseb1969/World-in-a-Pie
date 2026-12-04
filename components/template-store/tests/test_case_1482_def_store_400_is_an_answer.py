"""Def-Store's 400 for an ambiguous value is an answer, and a skip says which.

The client read only the 409 from the shared identifier resolver as an
ambiguity. Def-Store's own value lookup answers 400 for the same thing — an
unscoped value that lives in several namespaces (its two GET routes raise it
from `AmbiguousTerminologyValueError`) — and that fell through to a plain
`DefStoreError`, so the scan recorded the reference with the reason "Def-Store
did not answer: Failed to get terminology: 400 - …", a sentence about a service
that had in fact replied. The client now maps both codes to
`DefStoreAmbiguousError`; a 400 carries no candidate list, only the namespaces
inside its message.

A refusal that is not about ambiguity keeps its own reason: "did not answer" is
reserved for a Def-Store that really gave none.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import httpx
import pytest
from httpx import AsyncClient

from template_store.services import def_store_client as dsc
from template_store.services import integrity_service as svc
from template_store.services.def_store_client import DefStoreError

from .test_case_1278_dead_def_store import _CountingDefStore, _mine, _skips_for

INTEGRITY = "/health/integrity"

# Def-Store's own 400 body: `detail` is a plain string, not the resolver's dict.
AMBIGUITY_400 = (
    "Terminology value 'C1482_COLORS' exists in multiple namespaces "
    "['qwen-case-1482', 'qwen-case-1482b'] — pass namespace to disambiguate"
)


def _answering(status_code: int, body: dict[str, Any]):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json=body)

    real = httpx.AsyncClient

    def mocked(*args: Any, **kwargs: Any):
        return real(*args, transport=httpx.MockTransport(handler), **kwargs)

    return mocked


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["by_value", "by_id"])
async def test_the_client_reads_a_400_as_ambiguous(route: str):
    """Both of Def-Store's terminology GET routes answer 400 for an ambiguous
    value; neither is an outage."""
    client = dsc.DefStoreClient(base_url="http://def-store", api_key="k")
    with _patched_transport(lambda request: httpx.Response(400, json={"detail": AMBIGUITY_400})):
        if route == "by_value":
            awaitable = client.get_terminology(terminology_value="C1482_COLORS")
        else:
            awaitable = client.get_terminology(terminology_id="C1482_COLORS")
        with pytest.raises(dsc.DefStoreAmbiguousError) as caught:
            await awaitable

    assert str(caught.value) == AMBIGUITY_400, "Def-Store's own explanation is kept"
    assert caught.value.candidates == [], "the 400 carries no candidate list"
    assert caught.value.unavailable is False


def _patched_transport(handler):
    """Point the client's httpx at an in-process transport."""
    real = httpx.AsyncClient

    def mocked(*args: Any, **kwargs: Any):
        return real(*args, transport=httpx.MockTransport(handler), **kwargs)

    return patch.object(dsc.httpx, "AsyncClient", mocked)


@pytest.mark.asyncio
async def test_a_400_ambiguity_is_skipped_as_ambiguous_not_as_silence(
    client: AsyncClient, auth_headers,
):
    """End to end: a reference def-store answers 400 about is recorded as an
    ambiguous reference, the scan keeps asking, and nothing claims a silence."""
    mine = await _mine(client, auth_headers, [("C1482_A", ["GENDER", "COUNTRY"]),
                                             ("C1482_B", ["DOC_STATUS"])])

    real_client = dsc.DefStoreClient(base_url="http://def-store", api_key="k")
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(400, json={"detail": AMBIGUITY_400})

    with (
        patch.object(svc, "get_def_store_client", return_value=real_client),
        _patched_transport(handler),
    ):
        resp = await client.get(INTEGRITY, headers=auth_headers, params={"limit": 0})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    skips = _skips_for(body, mine)
    assert len(skips) == 3, skips
    assert {s["reason"] for s in skips} == {f"Ambiguous reference: {AMBIGUITY_400}"}, skips
    assert len(asked) == 3, "the scan stopped asking after the first 400"
    assert not any("did not answer" in s["reason"] for s in body["checks_skipped"]), \
        body["checks_skipped"]
    assert body["status"] == "incomplete", body


@pytest.mark.asyncio
async def test_a_refusal_that_is_not_about_ambiguity_says_so(
    client: AsyncClient, auth_headers,
):
    """A 4xx other than the ambiguity codes is Def-Store refusing this lookup,
    which is not the same sentence as a service that gave no answer."""
    mine = await _mine(client, auth_headers, [("C1482_F", ["GENDER", "COUNTRY"]),
                                             ("C1482_G", ["DOC_STATUS"])])

    refusing = _CountingDefStore(DefStoreError("Failed to get terminology: 422 - bad id"))
    with patch.object(svc, "get_def_store_client", return_value=refusing):
        resp = await client.get(INTEGRITY, headers=auth_headers, params={"limit": 0})

    body = resp.json()
    reasons = [s["reason"] for s in _skips_for(body, mine)]
    assert reasons == ["Def-Store refused the lookup: Failed to get terminology: 422 - bad id"] * 3, \
        reasons
    assert len(refusing.calls) == 3, "the scan stopped after the first refusal"


@pytest.mark.asyncio
async def test_a_real_outage_keeps_the_did_not_answer_wording(
    client: AsyncClient, auth_headers,
):
    """The outage path keeps the words that mean it: the failing ask and the
    references after it all say Def-Store did not answer."""
    mine = await _mine(client, auth_headers, [("C1482_H", ["GENDER", "COUNTRY"]),
                                             ("C1482_I", ["DOC_STATUS"])])

    down = _CountingDefStore(DefStoreError("connection refused", unavailable=True))
    with patch.object(svc, "get_def_store_client", return_value=down):
        resp = await client.get(INTEGRITY, headers=auth_headers, params={"limit": 0})

    body = resp.json()
    reasons = [s["reason"] for s in _skips_for(body, mine)]
    assert sum(1 for r in reasons if r.startswith("Def-Store did not answer: ")) == 1, reasons
    assert sum(1 for r in reasons
               if r == "Def-Store did not answer earlier in this scan") == 2, reasons
    assert not any(r.startswith("Def-Store refused") for r in reasons), reasons
