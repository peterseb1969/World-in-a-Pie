"""/validate asks the Registry once per request whether an id is canonical.

Naming a terminology by a canonical id that is not UUID-shaped, with no
namespace, is confirmed by ``terminology_coordinates_by_id`` — one uncached
Registry call. The bulk door carries that answer across its items, so a body
naming one terminology throughout asks once; a single ``/validate`` has one
item and asks once. Nothing carries to the next request, and an outage is not
an answer, so a Registry that does not answer is refused (503) afresh.
"""

import uuid

import pytest
from httpx import AsyncClient

from wip_auth.registry_client import RegistryUnavailableError

API = "/api/def-store"
PREFIXED_NS = "pfx-1472"


async def _prefixed_terminology(client: AsyncClient, headers: dict, value: str, *terms: str) -> str:
    """A terminology whose canonical id is minted prefixed: not UUID-shaped,
    so with no namespace the door takes it only once the Registry confirms it."""
    from registry.models.namespace import Namespace

    if await Namespace.find_one({"prefix": PREFIXED_NS}) is None:
        await Namespace(
            namespace_id=str(uuid.uuid4()),
            prefix=PREFIXED_NS, description="prefixed ids",
            id_config={"terminologies": {"algorithm": "prefixed", "prefix": "T1472-"}},
        ).insert()
    r = await client.post(f"{API}/terminologies", headers=headers, json=[{
        "value": value, "label": value, "namespace": PREFIXED_NS,
    }])
    tid = r.json()["results"][0]["id"]
    assert tid.startswith("T1472-"), r.text
    if terms:
        r = await client.post(f"{API}/terminologies/{tid}/terms", headers=headers,
                              json=[{"value": t} for t in terms])
        assert r.json()["failed"] == 0, r.text
    return tid


@pytest.fixture
def confirmation_calls(monkeypatch) -> list[str]:
    """Every identifier the request asked the Registry to confirm as a
    canonical id, in the order it asked."""
    from def_store.api import terms

    calls: list[str] = []
    confirm = terms.terminology_coordinates_by_id

    async def counting(raw_id: str):
        calls.append(raw_id)
        return await confirm(raw_id)

    monkeypatch.setattr(terms, "terminology_coordinates_by_id", counting)
    return calls


@pytest.mark.asyncio
async def test_a_bulk_body_naming_one_id_confirms_it_once(
    client: AsyncClient, auth_headers: dict, confirmation_calls: list[str],
):
    tid = await _prefixed_terminology(client, auth_headers, "PFX_1472_ONE", "alpha")

    r = await client.post(f"{API}/validate/bulk", headers=auth_headers, json={"items": [
        {"terminology_id": tid, "value": "alpha"},
        {"terminology_id": tid, "value": "beta"},
        {"terminology_id": tid, "value": "alpha"},
    ]})

    body = r.json()
    assert [i["valid"] for i in body["results"]] == [True, False, True], body
    assert [i["terminology_id"] for i in body["results"]] == [tid] * 3, body
    assert confirmation_calls == [tid], confirmation_calls


@pytest.mark.asyncio
async def test_the_next_request_asks_again(client: AsyncClient, auth_headers: dict,
                                          confirmation_calls: list[str]):
    """The memo is the request's: nothing about it survives to the next one."""
    tid = await _prefixed_terminology(client, auth_headers, "PFX_1472_TWICE", "alpha")

    for _ in range(2):
        r = await client.post(f"{API}/validate", headers=auth_headers,
                             json={"terminology_id": tid, "value": "alpha"})
        assert r.json()["valid"] is True, r.json()

    assert confirmation_calls == [tid, tid], confirmation_calls


@pytest.mark.asyncio
async def test_a_registry_that_does_not_answer_is_never_memoized(
    client: AsyncClient, auth_headers: dict, monkeypatch,
):
    from def_store.api import terms

    calls: list[str] = []

    async def outage(raw_id: str):
        calls.append(raw_id)
        raise RegistryUnavailableError("The Registry did not answer", "terminology lookup")

    monkeypatch.setattr(terms, "terminology_coordinates_by_id", outage)

    for _ in range(2):
        r = await client.post(f"{API}/validate", headers=auth_headers,
                             json={"terminology_id": "T1472-900001", "value": "x"})
        assert r.status_code == 503, r.text
        assert r.json()["error_code"] == "registry_unavailable", r.json()

    assert calls == ["T1472-900001", "T1472-900001"], calls


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/validate", "/validate/bulk"])
async def test_an_identifier_carrying_a_colon_is_not_confirmed_as_an_id(
    client: AsyncClient, auth_headers: dict, confirmation_calls: list[str], route: str,
):
    """``ns:VALUE`` carries its own namespace, so it needs none and is settled
    by that lookup: a miss there is answered as one that names nothing, and the
    canonical-id confirmation is not asked."""
    item = {"terminology_id": "no-such-ns:T1472-1", "value": "x"}
    body = item if route == "/validate" else {"items": [item]}

    r = await client.post(f"{API}{route}", headers=auth_headers, json=body)

    answer = r.json() if route == "/validate" else r.json()["results"][0]
    assert r.status_code == 200, r.text
    assert answer["valid"] is False and answer["error_code"] == "not_found", answer
    assert confirmation_calls == [], confirmation_calls
