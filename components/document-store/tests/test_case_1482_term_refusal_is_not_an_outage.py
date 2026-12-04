"""A def-store refusal about one term does not stop the scan asking about the rest.

`get_term` raised `unavailable=True` for any answer that was not 200 or 404, so
a 4xx — def-store replying about this one term — read as an outage. The integrity
scan latches on an outage (CASE-1278: stop asking a service that gave no answer),
which meant one refused term emptied `term_reference` for every later document of
the run: the scan went on without asking, and reported checks it never asked as
merely unchecked.

Only silence or a server error marks the service down now, the convention
template-store's client already uses. The refused reference is still recorded as
not run, so the verdict cannot read healthy.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio

from document_store.models.document import Document
from document_store.services import def_store_client as dsc
from document_store.services import integrity_service as svc
from document_store.services.def_store_client import DefStoreError

from .test_case_1278_dead_dependency import (
    NS_DOWN,
    _CountingDefStore,
    _CountingTemplateStore,
    _docs,
    _scan,
)

TERM_ID = "01a23f25-0000-7000-8000-000000000000"


def _transport(handler):
    """Point the client's httpx at an in-process transport."""
    real = httpx.AsyncClient

    def mocked(*args: Any, **kwargs: Any):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    return patch.object(dsc.httpx, "AsyncClient", mocked)


@pytest_asyncio.fixture
async def documents(session_mongo_client):
    from tests.conftest import _ensure_beanie

    await _ensure_beanie(session_mongo_client)
    # The term-existence cache is module-global and a run does not reset it, so
    # a scan beside this one could have settled these ids already.
    svc.clear_integrity_cache()
    for row in _docs(NS_DOWN, ["T1", "T2", "T3"], 2):
        await row.insert()
    yield
    await Document.find({"namespace": NS_DOWN}).delete()
    svc.clear_integrity_cache()


@pytest.mark.asyncio
async def test_a_refused_term_does_not_empty_the_rest_of_the_scan(documents):
    """Six references, one answered 400: all six are asked, and only the refused
    one counts as not run."""
    refused = f"{NS_DOWN}-T1-TERM0"
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        term_id = request.url.path.rsplit("/", 1)[-1]
        asked.append(term_id)
        if term_id == refused:
            return httpx.Response(400, json={"detail": "Term not found in readable scope"})
        return httpx.Response(200, json={"term_id": term_id, "status": "active"})

    client = dsc.DefStoreClient(base_url="http://def-store", api_key="k")
    with (
        patch.object(svc, "get_def_store_client", return_value=client),
        patch.object(svc, "get_template_store_client", return_value=_CountingTemplateStore()),
        _transport(handler),
    ):
        result = await svc.check_all_documents(namespace=NS_DOWN)

    assert len(asked) == 6, f"the scan stopped asking after the refusal: {asked}"
    assert result.summary.checks_not_run == {"term_reference:def-store": 1}, result.summary
    assert result.status == "incomplete", result.status


@pytest.mark.asyncio
async def test_a_service_that_gives_no_answer_still_stops_the_asking(documents):
    """The other side of the line is unchanged: one failed ask latches the run,
    and all six references are counted as not run."""
    def_store = _CountingDefStore(NS_DOWN)
    result = await _scan(NS_DOWN, def_store, _CountingTemplateStore())

    assert len(def_store.calls) == 1, f"the scan kept asking a silent service: {def_store.calls}"
    assert result.summary.checks_not_run == {"term_reference:def-store": 6}, result.summary
    assert result.status == "incomplete", result.status


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "expected_unavailable"),
    [(400, False), (403, False), (409, False), (500, True), (503, True)],
)
async def test_only_silence_or_a_server_error_says_the_service_is_down(
    status_code: int, expected_unavailable: bool,
):
    client = dsc.DefStoreClient(base_url="http://def-store", api_key="k")
    handler = lambda request: httpx.Response(status_code, json={"detail": "no"})  # noqa: E731
    with _transport(handler), pytest.raises(DefStoreError) as caught:
        await client.get_term(TERM_ID)

    assert caught.value.unavailable is expected_unavailable, (status_code, caught.value)


@pytest.mark.asyncio
async def test_a_term_def_store_does_not_have_returns_none():
    client = dsc.DefStoreClient(base_url="http://def-store", api_key="k")
    with _transport(lambda request: httpx.Response(404, json={"detail": "no"})):
        assert await client.get_term(TERM_ID) is None
