"""The URL import follows redirects and answers a remote's failure as 502.

- A redirect (an OBO PURL always answers one) is followed to the body.
- A redirect chain longer than 5 hops is a remote failure, not a 500.
- A remote error status, or a remote that cannot be reached, is 502
  naming the URL.
- An OBO Graph JSON body is refused with 400, pointing at /import-ontology.
- A format other than json or csv is refused with 400 before any fetch.

The remote is an httpx MockTransport under the service's own fetch client,
so httpx's redirect handling is what runs.
"""

import httpx
import pytest
from httpx import AsyncClient

from def_store.models.terminology import Terminology

URL_IMPORT = "/api/def-store/import-export/import/url"


def _remote(monkeypatch, handler):
    """The URL fetch talks to ``handler``. Only a client built with
    follow_redirects is redirected: def-store's other clients (its Registry
    calls) keep their own transport. A fetch client built without it would
    reach the real network and fail these tests, as it should."""
    real = httpx.AsyncClient

    class _Client(real):
        def __init__(self, *args, **kwargs):
            if kwargs.get("follow_redirects"):
                kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)


def _csv_params(url, value):
    return {
        "url": url, "format": "csv", "namespace": "wip",
        "terminology_value": value, "terminology_label": value.title(),
    }


@pytest.mark.asyncio
async def test_a_redirect_is_followed(client: AsyncClient, auth_headers: dict, monkeypatch):
    def handler(request):
        if request.url.host == "purl.example":
            return httpx.Response(302, headers={"Location": "https://files.example/vocab.csv"})
        return httpx.Response(200, text="value,label\nA,Alpha\n")

    _remote(monkeypatch, handler)
    response = await client.post(
        URL_IMPORT, headers=auth_headers,
        params=_csv_params("http://purl.example/vocab.csv", "PROBE_1633_REDIRECT"),
    )
    assert response.status_code == 200, response.text
    assert await Terminology.find_one({"value": "PROBE_1633_REDIRECT"}) is not None


@pytest.mark.asyncio
async def test_a_redirect_loop_is_502(client: AsyncClient, auth_headers: dict, monkeypatch):
    _remote(monkeypatch, lambda request: httpx.Response(302, headers={"Location": str(request.url)}))
    url = "http://loop.example/vocab.csv"
    response = await client.post(URL_IMPORT, headers=auth_headers, params=_csv_params(url, "PROBE_1633_LOOP"))
    assert response.status_code == 502, response.text
    assert url in response.json()["detail"]


@pytest.mark.asyncio
async def test_a_remote_error_status_is_502(client: AsyncClient, auth_headers: dict, monkeypatch):
    _remote(monkeypatch, lambda request: httpx.Response(404))
    url = "http://files.example/missing.csv"
    response = await client.post(URL_IMPORT, headers=auth_headers, params=_csv_params(url, "PROBE_1633_404"))
    assert response.status_code == 502, response.text
    detail = response.json()["detail"]
    assert url in detail and "404" in detail


@pytest.mark.asyncio
async def test_an_unreachable_remote_is_502(client: AsyncClient, auth_headers: dict, monkeypatch):
    def handler(request):
        raise httpx.ConnectError("connection refused", request=request)

    _remote(monkeypatch, handler)
    url = "http://down.example/vocab.csv"
    response = await client.post(URL_IMPORT, headers=auth_headers, params=_csv_params(url, "PROBE_1633_DOWN"))
    assert response.status_code == 502, response.text
    assert url in response.json()["detail"]


@pytest.mark.asyncio
async def test_obo_graph_json_is_refused(client: AsyncClient, auth_headers: dict, monkeypatch):
    _remote(monkeypatch, lambda request: httpx.Response(200, json={"graphs": [{"id": "x", "nodes": []}]}))
    response = await client.post(
        URL_IMPORT, headers=auth_headers,
        params={"url": "http://purl.example/onto.json", "format": "json", "namespace": "wip"},
    )
    assert response.status_code == 400, response.text
    assert "import-ontology" in response.json()["detail"]


@pytest.mark.asyncio
async def test_an_unknown_format_is_refused_before_fetching(
    client: AsyncClient, auth_headers: dict, monkeypatch,
):
    fetched = []

    def handler(request):
        fetched.append(request.url)
        return httpx.Response(200, text="")

    _remote(monkeypatch, handler)
    response = await client.post(
        URL_IMPORT, headers=auth_headers,
        params={"url": "http://purl.example/onto.obo", "format": "obo", "namespace": "wip"},
    )
    assert response.status_code == 400, response.text
    assert fetched == []
