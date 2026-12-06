"""A document entry's identity-values synonym can be replaced in place.

A document's identity values are registered as a synonym qualified by its
template. Where one of them is a reference, the synonym used to hold the
submitted spelling, so a child document carrying its parent's name became one
more bearer of that name, and a bare reference to the parent turned
ambiguous. /entries/replace-identity-synonym swaps that synonym for one
holding the resolved id: the claim moves with it, and a retired document's
synonym stays retired.
"""

import pytest
from httpx import AsyncClient

from registry.models.composite_key_claim import CompositeKeyClaim
from registry.models.entry import RegistryEntry
from registry.services.hash import HashService

NS = "default"
TPL = "NODE1638"


async def _post(client, auth_headers, path, body) -> dict:
    r = await client.post(f"/api/registry{path}", json=body, headers=auth_headers)
    assert r.status_code == 200, r.text
    return r.json()


async def _doc(client, auth_headers, identity: dict, template: str = TPL) -> str:
    data = await _post(client, auth_headers, "/entries/register", [{
        "namespace": NS, "entity_type": "documents",
        "composite_key": {"ns": NS, "template_id": f"TPL-{template}"},
        "identity_values": identity,
        "synonym_values": {"@template": template, **identity},
    }])
    result = data["results"][0]
    assert result["status"] == "created", result
    return result["registry_id"]


async def _replace(client, auth_headers, entry_id: str, identity: dict) -> dict:
    data = await _post(client, auth_headers, "/entries/replace-identity-synonym", [{
        "entry_id": entry_id, "synonym_values": {"@template": TPL, **identity},
    }])
    return data["results"][0]


async def _bearers(client, auth_headers, value: str) -> list[str]:
    data = await _post(client, auth_headers, "/entries/lookup/candidates", [{
        "value": value, "namespace": NS, "entity_type": "documents",
    }])
    return sorted(c["entry_id"] for c in data["results"][0]["candidates"])


async def _claim_owner(key: dict) -> str | None:
    claim = await CompositeKeyClaim.get_motor_collection().find_one({
        "namespace": NS, "entity_type": "documents",
        "composite_key_hash": HashService.compute_composite_key_hash(key),
    })
    return claim["owner_entry_id"] if claim else None


@pytest.mark.asyncio
async def test_a_child_stops_bearing_its_parents_name(client: AsyncClient, auth_headers: dict):
    """The case's tree: once France's synonym holds Europe's id instead of
    "Europe", the bare name has one bearer again."""
    world = await _doc(client, auth_headers, {"name": "World1638"})
    europe = await _doc(client, auth_headers, {"name": "Europe1638", "parent": "World1638"})
    france = await _doc(client, auth_headers, {"name": "France1638", "parent": "Europe1638"})
    assert await _bearers(client, auth_headers, "Europe1638") == sorted([europe, france])

    assert (await _replace(client, auth_headers, europe,
                           {"name": "Europe1638", "parent": world}))["status"] == "replaced"
    assert (await _replace(client, auth_headers, france,
                           {"name": "France1638", "parent": europe}))["status"] == "replaced"

    assert await _bearers(client, auth_headers, "Europe1638") == [europe]
    assert await _bearers(client, auth_headers, "World1638") == [world]


@pytest.mark.asyncio
async def test_the_claim_moves_to_the_new_key(client: AsyncClient, auth_headers: dict):
    parent = await _doc(client, auth_headers, {"name": "P1638a"})
    child = await _doc(client, auth_headers, {"name": "C1638a", "parent": "P1638a"})
    old = {"@template": TPL, "name": "C1638a", "parent": "P1638a"}
    new = {"@template": TPL, "name": "C1638a", "parent": parent}

    await _replace(client, auth_headers, child, {"name": "C1638a", "parent": parent})

    assert await _claim_owner(new) == child
    assert await _claim_owner(old) is None


@pytest.mark.asyncio
async def test_a_second_replace_is_unchanged(client: AsyncClient, auth_headers: dict):
    parent = await _doc(client, auth_headers, {"name": "P1638b"})
    child = await _doc(client, auth_headers, {"name": "C1638b", "parent": "P1638b"})
    await _replace(client, auth_headers, child, {"name": "C1638b", "parent": parent})

    again = await _replace(client, auth_headers, child, {"name": "C1638b", "parent": parent})

    assert again["status"] == "unchanged"
    entry = await RegistryEntry.find_one({"entry_id": child})
    assert len([s for s in entry.synonyms if "@template" in s.composite_key]) == 1


@pytest.mark.asyncio
async def test_a_retired_documents_synonym_stays_retired_until_revival(
    client: AsyncClient, auth_headers: dict,
):
    parent = await _doc(client, auth_headers, {"name": "P1638c"})
    child = await _doc(client, auth_headers, {"name": "C1638c", "parent": "P1638c"})
    await _post(client, auth_headers, "/entries/deactivate", [{"entry_id": child}])
    new = {"@template": TPL, "name": "C1638c", "parent": parent}

    assert (await _replace(client, auth_headers, child,
                           {"name": "C1638c", "parent": parent}))["status"] == "replaced"
    assert await _claim_owner(new) is None
    assert await _bearers(client, auth_headers, "C1638c") == []

    await _post(client, auth_headers, "/entries/reactivate", [{"entry_id": child}])
    assert await _claim_owner(new) == child
    assert await _bearers(client, auth_headers, "C1638c") == [child]
    assert await _bearers(client, auth_headers, "P1638c") == [parent]


@pytest.mark.asyncio
async def test_a_new_key_another_entry_holds_is_a_conflict(client: AsyncClient, auth_headers: dict):
    parent = await _doc(client, auth_headers, {"name": "P1638d"})
    holder = await _doc(client, auth_headers, {"name": "C1638d", "parent": parent})
    child = await _doc(client, auth_headers, {"name": "C1638d", "parent": "P1638d"})

    answer = await _replace(client, auth_headers, child, {"name": "C1638d", "parent": parent})

    assert answer["status"] == "conflict"
    assert answer["details"]["holder"] == holder
    entry = await RegistryEntry.find_one({"entry_id": child})
    assert [s.composite_key["parent"] for s in entry.synonyms if "@template" in s.composite_key] == [
        "P1638d"]


@pytest.mark.asyncio
async def test_an_unqualified_synonym_is_refused(client: AsyncClient, auth_headers: dict):
    child = await _doc(client, auth_headers, {"name": "C1638e"})
    data = await _post(client, auth_headers, "/entries/replace-identity-synonym", [{
        "entry_id": child, "synonym_values": {"name": "C1638e"},
    }])
    assert data["results"][0]["error_code"] == "invalid_request"
