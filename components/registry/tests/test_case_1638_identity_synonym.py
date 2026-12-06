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
    """Replace with the resolved form; "parent" is the referent field."""
    data = await _post(client, auth_headers, "/entries/replace-identity-synonym", [{
        "entry_id": entry_id, "synonym_values": {"@template": TPL, **identity},
        "resolved_keys": ["parent"] if "parent" in identity else [],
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
        "entry_id": child, "synonym_values": {"name": "C1638e"}, "resolved_keys": [],
    }])
    assert data["results"][0]["error_code"] == "invalid_request"



@pytest.mark.asyncio
async def test_a_merged_in_copy_of_another_documents_synonym_stays(
    client: AsyncClient, auth_headers: dict,
):
    """A merge copies the merged-away document's synonyms onto the survivor.
    Replacing the survivor's own synonym keeps the copy that carries the other
    name, so a bare reference by that name still resolves to the survivor."""
    parent = await _doc(client, auth_headers, {"name": "P1638f"})
    survivor = await _doc(client, auth_headers, {"name": "Europe1638f", "parent": "P1638f"})
    merged = await _doc(client, auth_headers, {"name": "Europa1638f", "parent": "P1638f"})
    await _post(client, auth_headers, "/synonyms/merge", [{
        "preferred_id": survivor, "deprecated_id": merged,
    }])
    copied = {"@template": TPL, "name": "Europa1638f", "parent": "P1638f"}

    answer = await _replace(client, auth_headers, survivor, {"name": "Europe1638f", "parent": parent})

    assert answer["status"] == "replaced"
    assert await _bearers(client, auth_headers, "Europa1638f") == [survivor]
    assert await _claim_owner(copied) == survivor
    assert await _claim_owner({"@template": TPL, "name": "Europe1638f", "parent": "P1638f"}) is None


@pytest.mark.asyncio
async def test_a_copy_that_only_spelled_the_referent_otherwise_is_folded_in(
    client: AsyncClient, auth_headers: dict,
):
    """A merged-in copy whose only difference is the referent's spelling names
    the same identity: it gives way to the resolved synonym too."""
    parent = await _doc(client, auth_headers, {"name": "P1638g"})
    alias = await _doc(client, auth_headers, {"name": "P1638g-alias"})
    survivor = await _doc(client, auth_headers, {"name": "C1638g", "parent": "P1638g"})
    merged = await _doc(client, auth_headers, {"name": "C1638g", "parent": "P1638g-alias"})
    await _post(client, auth_headers, "/synonyms/merge", [{
        "preferred_id": survivor, "deprecated_id": merged,
    }])

    await _replace(client, auth_headers, survivor, {"name": "C1638g", "parent": parent})

    entry = await RegistryEntry.find_one({"entry_id": survivor})
    identity = [s.composite_key for s in entry.synonyms
                if "@template" in s.composite_key and not s.merged_from]
    assert identity == [{"@template": TPL, "name": "C1638g", "parent": parent}]
    assert await _bearers(client, auth_headers, "P1638g-alias") == [alias]


@pytest.mark.asyncio
async def test_a_merged_away_documents_copy_is_replaced_on_its_survivor(
    client: AsyncClient, auth_headers: dict,
):
    """Both written with the parent's name, then merged: the survivor holds
    its own spelled synonym and the merged-away document's spelled copy, so it
    bears the parent's name twice over. Replacing each document's synonym
    (the merged-away one's on the survivor) leaves the parent its name's only
    bearer, and the merged-away name still resolving to the survivor."""
    parent = await _doc(client, auth_headers, {"name": "P1638h"})
    survivor = await _doc(client, auth_headers, {"name": "Europe1638h", "parent": "P1638h"})
    merged = await _doc(client, auth_headers, {"name": "Europa1638h", "parent": "P1638h"})
    await _post(client, auth_headers, "/synonyms/merge", [{
        "preferred_id": survivor, "deprecated_id": merged,
    }])

    own = await _replace(client, auth_headers, survivor, {"name": "Europe1638h", "parent": parent})
    copy = await _replace(client, auth_headers, merged, {"name": "Europa1638h", "parent": parent})

    assert (own["status"], copy["status"], copy["entry_id"]) == ("replaced", "replaced", merged)
    assert await _bearers(client, auth_headers, "P1638h") == [parent]
    assert await _bearers(client, auth_headers, "Europa1638h") == [survivor]
    assert await _claim_owner({"@template": TPL, "name": "Europa1638h", "parent": parent}) == survivor
    again = await _replace(client, auth_headers, merged, {"name": "Europa1638h", "parent": parent})
    assert again["status"] == "unchanged"
