"""lookup_entry_namespaces — bulk entry_id -> namespace fetch (CASE-609).

Isolation enforcement needs each resolved reference's owning namespace;
this pins the request shape, the found/not_found filtering, and the
empty-input short-circuit.
"""

import httpx
import pytest

from wip_auth.registry_client import RegistryClientBase

BASE = "http://registry.test:8001"


@pytest.mark.asyncio
async def test_empty_input_short_circuits_without_http():
    client = RegistryClientBase(base_url=BASE, api_key="k")
    assert await client.lookup_entry_namespaces([]) == {}


@pytest.mark.asyncio
async def test_found_entries_map_to_namespaces(httpx_mock):
    httpx_mock.add_response(
        url=f"{BASE}/api/registry/entries/lookup/by-id",
        json={
            "results": [
                {"index": 0, "status": "found", "entry_id": "id-a", "namespace": "ns-a"},
                {"index": 1, "status": "not_found"},
                {"index": 2, "status": "found", "entry_id": "id-c", "namespace": "ns-c"},
            ]
        },
    )
    client = RegistryClientBase(base_url=BASE, api_key="k")
    result = await client.lookup_entry_namespaces(["id-a", "id-b", "id-c"])
    assert result == {"id-a": "ns-a", "id-c": "ns-c"}

    import json
    request = httpx_mock.get_requests()[0]
    payload = json.loads(request.content)
    assert payload == [{"entry_id": "id-a"}, {"entry_id": "id-b"}, {"entry_id": "id-c"}]


@pytest.mark.asyncio
async def test_non_200_returns_empty(httpx_mock):
    httpx_mock.add_response(
        url=f"{BASE}/api/registry/entries/lookup/by-id",
        status_code=503,
    )
    client = RegistryClientBase(base_url=BASE, api_key="k")
    assert await client.lookup_entry_namespaces(["id-a"]) == {}


# place_entries — an entry's namespace whatever its status. The bulk lookup
# sees active entries only; a merged-away or deactivated target still lives
# in a namespace, and a caller deciding who may see it needs that namespace.


@pytest.mark.asyncio
async def test_place_entries_reads_entries_the_bulk_lookup_misses(httpx_mock):
    httpx_mock.add_response(
        url=f"{BASE}/api/registry/entries/lookup/by-id",
        json={"results": [
            {"index": 0, "status": "found", "entry_id": "id-a", "namespace": "ns-a"},
            {"index": 1, "status": "not_found"},
            {"index": 2, "status": "not_found"},
        ]},
    )
    httpx_mock.add_response(
        url=f"{BASE}/api/registry/entries/id-merged",
        json={"entry_id": "id-merged", "namespace": "ns-c", "status": "inactive"},
    )
    httpx_mock.add_response(url=f"{BASE}/api/registry/entries/id-gone", status_code=404)
    client = RegistryClientBase(base_url=BASE, api_key="k")
    placed = await client.place_entries(["id-a", "id-merged", "id-gone"])
    assert placed == {"id-a": "ns-a", "id-merged": "ns-c"}


def _bulk_misses(httpx_mock):
    httpx_mock.add_response(
        url=f"{BASE}/api/registry/entries/lookup/by-id",
        json={"results": [{"index": 0, "status": "not_found"}]},
    )


# The per-id read follows the bulk lookup's rule: a read the Registry did not
# answer is the outage, a read it refused is RegistryError, and a 404 is the
# definite answer "no entry".

@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [
    {"status_code": 503},
    {"status_code": 500},
    {"status_code": 429},
    {"content": b"<html>gateway gave up</html>"},
    {"json": ["not", "an", "entry"]},
], ids=["503", "500", "429", "unreadable", "not-an-object"])
async def test_an_unanswered_per_id_read_is_an_outage(httpx_mock, answer):
    from wip_auth.registry_client import RegistryError, RegistryUnavailableError

    _bulk_misses(httpx_mock)
    httpx_mock.add_response(url=f"{BASE}/api/registry/entries/id-x", **answer)
    client = RegistryClientBase(base_url=BASE, api_key="k")
    with pytest.raises(RegistryUnavailableError) as failed:
        await client.place_entries(["id-x"])
    assert not isinstance(failed.value, RegistryError)
    assert failed.value.operation == "entry read"


@pytest.mark.asyncio
async def test_a_dropped_connection_on_the_per_id_read_is_an_outage(httpx_mock):
    from wip_auth.registry_client import RegistryUnavailableError

    _bulk_misses(httpx_mock)
    httpx_mock.add_exception(httpx.ConnectError("connection refused"),
                             url=f"{BASE}/api/registry/entries/id-x")
    client = RegistryClientBase(base_url=BASE, api_key="k")
    with pytest.raises(RegistryUnavailableError):
        await client.place_entries(["id-x"])


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [400, 403])
async def test_a_refused_per_id_read_is_an_answer(httpx_mock, status_code):
    from wip_auth.registry_client import RegistryError, RegistryUnavailableError

    _bulk_misses(httpx_mock)
    httpx_mock.add_response(url=f"{BASE}/api/registry/entries/id-x", status_code=status_code)
    client = RegistryClientBase(base_url=BASE, api_key="k")
    with pytest.raises(RegistryError) as failed:
        await client.place_entries(["id-x"])
    assert not isinstance(failed.value, RegistryUnavailableError)


@pytest.mark.asyncio
@pytest.mark.parametrize("route_missing", [False, True], ids=["candidates", "by-id-fallback"])
async def test_an_unreadable_candidates_or_by_id_answer_is_an_outage(httpx_mock, route_missing):
    """resolve_candidates calls every failure the outage; a 200 whose body
    is not the answer is one too, on its own read and on the by-id fallback
    for a Registry without the candidates route."""
    from wip_auth.registry_client import RegistryUnavailableError

    if route_missing:
        httpx_mock.add_response(
            url=f"{BASE}/api/registry/entries/lookup/candidates", status_code=404,
        )
        httpx_mock.add_response(
            url=f"{BASE}/api/registry/entries/lookup/by-id", content=b"<html>",
        )
    else:
        httpx_mock.add_response(
            url=f"{BASE}/api/registry/entries/lookup/candidates", json={"results": "x"},
        )
    client = RegistryClientBase(base_url=BASE, api_key="k")
    with pytest.raises(RegistryUnavailableError):
        await client.resolve_candidates("ns", None, "value")


@pytest.mark.asyncio
async def test_place_entries_refuses_when_the_bulk_lookup_fails(httpx_mock):
    from wip_auth.registry_client import RegistryUnavailableError

    httpx_mock.add_response(
        url=f"{BASE}/api/registry/entries/lookup/by-id", status_code=503,
    )
    client = RegistryClientBase(base_url=BASE, api_key="k")
    with pytest.raises(RegistryUnavailableError):
        await client.place_entries(["id-x"])


# The request itself failing, in each of the four ways, is the Registry not
# answering — RegistryUnavailableError, the class a caller retries — never the
# plain RegistryError that says the Registry settled this request and refused
# it. A 4xx is the second of those: it is an answer about what was sent.

@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [429, 500, 503])
async def test_an_error_status_on_the_bulk_lookup_is_an_outage(httpx_mock, status_code):
    from wip_auth.registry_client import RegistryError, RegistryUnavailableError

    httpx_mock.add_response(
        url=f"{BASE}/api/registry/entries/lookup/by-id", status_code=status_code,
    )
    client = RegistryClientBase(base_url=BASE, api_key="k")
    with pytest.raises(RegistryUnavailableError) as failed:
        await client.lookup_entry_namespaces(["id-a"], raise_on_error=True)
    assert not isinstance(failed.value, RegistryError)
    assert failed.value.operation == "entry namespace lookup"
    assert f"HTTP {status_code}" in str(failed.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [400, 403, 404])
async def test_a_refused_bulk_lookup_is_an_answer_not_an_outage(httpx_mock, status_code):
    """A 4xx is the Registry settling the request, so a caller that retries
    only on an outage does not retry it."""
    from wip_auth.registry_client import RegistryError, RegistryUnavailableError

    httpx_mock.add_response(
        url=f"{BASE}/api/registry/entries/lookup/by-id", status_code=status_code,
    )
    client = RegistryClientBase(base_url=BASE, api_key="k")
    with pytest.raises(RegistryError) as failed:
        await client.lookup_entry_namespaces(["id-a"], raise_on_error=True)
    assert not isinstance(failed.value, RegistryUnavailableError)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    httpx.ConnectError("connection refused"),
    httpx.ReadTimeout("timed out"),
])
async def test_a_connection_failure_on_the_bulk_lookup_is_an_outage(httpx_mock, error):
    from wip_auth.registry_client import RegistryError, RegistryUnavailableError

    httpx_mock.add_exception(error)
    client = RegistryClientBase(base_url=BASE, api_key="k")
    with pytest.raises(RegistryUnavailableError) as failed:
        await client.lookup_entry_namespaces(["id-a"], raise_on_error=True)
    assert not isinstance(failed.value, RegistryError)
    assert type(error).__name__ in str(failed.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    b"<html>gateway gave up</html>",
    b'["not", "an", "answer"]',
    b'{"results": {"id-a": "ns"}}',
    b'{"results": ["id-a"]}',
])
async def test_a_200_whose_body_is_not_the_lookup_answer_is_an_outage(httpx_mock, body):
    """A 200 that cannot be read as the answer places nothing: the caller
    learned nothing about where its targets live, which is the outage a retry
    is for — not the empty map that means "the Registry says these are gone"."""
    from wip_auth.registry_client import RegistryError, RegistryUnavailableError

    httpx_mock.add_response(
        url=f"{BASE}/api/registry/entries/lookup/by-id", content=body,
    )
    client = RegistryClientBase(base_url=BASE, api_key="k")
    with pytest.raises(RegistryUnavailableError) as failed:
        await client.lookup_entry_namespaces(["id-a"], raise_on_error=True)
    assert not isinstance(failed.value, RegistryError)


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [429, 503])
async def test_an_unanswered_lookup_answers_empty_when_not_asked_to_raise(httpx_mock, status_code):
    """Without raise_on_error the lookup stays a fetch that failed: {} — the
    outage class raised at this level is not the caller's answer to pass on."""
    httpx_mock.add_response(
        url=f"{BASE}/api/registry/entries/lookup/by-id", status_code=status_code,
    )
    client = RegistryClientBase(base_url=BASE, api_key="k")
    assert await client.lookup_entry_namespaces(["id-a"]) == {}


def _answer(httpx_mock, *results):
    httpx_mock.add_response(
        url=f"{BASE}/api/registry/entries/lookup/by-id", json={"results": list(results)},
    )


@pytest.mark.asyncio
async def test_an_item_the_registry_failed_on_is_an_outage_when_asked_to_raise(httpx_mock):
    """A 200 whose results hold an `error` item answered the request but not
    that id: a caller that must not pass an unplaced target as "nowhere"
    gets an error naming the id, not a map without it. A row coded for the
    Registry's own failure is the outage class, never the plain RegistryError
    a refusal of the item raises."""
    from wip_auth.registry_client import RegistryError, RegistryUnavailableError

    _answer(
        httpx_mock,
        {"index": 0, "status": "found", "entry_id": "id-a", "namespace": "ns-a"},
        {"index": 1, "status": "error", "error_code": "internal_error", "error": "boom"},
    )
    client = RegistryClientBase(base_url=BASE, api_key="k")
    with pytest.raises(RegistryUnavailableError) as failed:
        await client.lookup_entry_namespaces(["id-a", "id-b"], raise_on_error=True)
    assert not isinstance(failed.value, RegistryError)
    assert "id-b" in str(failed.value) and "internal_error" in str(failed.value)


@pytest.mark.asyncio
async def test_an_item_the_registry_refused_is_an_answer_not_an_outage(httpx_mock):
    """A row coded for what the caller sent (an unknown entity type, a taken
    key) is the Registry settling this id: RegistryError, and not the outage
    class a caller would retry."""
    from wip_auth.registry_client import RegistryError, RegistryUnavailableError

    for code in ("invalid_request", "already_exists", "not_found", "concurrency_conflict"):
        _answer(httpx_mock, {"index": 0, "status": "error", "error_code": code, "error": "no"})
        client = RegistryClientBase(base_url=BASE, api_key="k")
        with pytest.raises(RegistryError) as failed:
            await client.lookup_entry_namespaces(["id-a"], raise_on_error=True)
        assert not isinstance(failed.value, RegistryUnavailableError), code
        assert "id-a" in str(failed.value)


@pytest.mark.asyncio
async def test_ambiguous_and_not_found_items_are_answers_not_outages(httpx_mock):
    _answer(
        httpx_mock,
        {"index": 0, "status": "ambiguous", "error_code": "ambiguous"},
        {"index": 1, "status": "not_found"},
    )
    client = RegistryClientBase(base_url=BASE, api_key="k")
    assert await client.lookup_entry_namespaces(["id-a", "id-b"], raise_on_error=True) == {}


@pytest.mark.asyncio
async def test_without_raise_an_error_item_is_left_out_as_before(httpx_mock):
    _answer(httpx_mock, {"index": 0, "status": "error", "error_code": "internal_error"})
    client = RegistryClientBase(base_url=BASE, api_key="k")
    assert await client.lookup_entry_namespaces(["id-a"]) == {}


@pytest.mark.asyncio
async def test_place_entries_reads_an_id_the_bulk_lookup_failed_on(httpx_mock):
    """An error item answers the request but not that id. place_entries reads
    such an id one by one, as it reads a miss, so one id the bulk lookup
    failed on does not cost the answers for every other id."""
    _answer(
        httpx_mock,
        {"index": 0, "status": "found", "entry_id": "id-a", "namespace": "ns-a"},
        {"index": 1, "status": "error", "error_code": "internal_error", "error": "boom"},
    )
    httpx_mock.add_response(
        url=f"{BASE}/api/registry/entries/id-b",
        json={"entry_id": "id-b", "namespace": "ns-b", "status": "active"},
    )
    client = RegistryClientBase(base_url=BASE, api_key="k")
    assert await client.place_entries(["id-a", "id-b"]) == {"id-a": "ns-a", "id-b": "ns-b"}


@pytest.mark.asyncio
async def test_place_entries_refuses_when_the_failed_id_cannot_be_read_either(httpx_mock):
    from wip_auth.registry_client import RegistryUnavailableError

    _answer(httpx_mock, {"index": 0, "status": "error", "error_code": "internal_error"})
    httpx_mock.add_response(url=f"{BASE}/api/registry/entries/id-a", status_code=500)
    client = RegistryClientBase(base_url=BASE, api_key="k")
    with pytest.raises(RegistryUnavailableError):
        await client.place_entries(["id-a"])
