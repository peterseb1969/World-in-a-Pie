"""A document's identity synonym holds a reference field's resolved id.

A tree kept in one template whose identity includes the parent reference used
to lose bare references to a node once it had a child: the child's identity
synonym held the parent's name, so the child became one more bearer of it.
The synonym now holds the referent's canonical id, as the identity hash does.
The rehash pass replaces the spelling synonym an entry written before holds.
"""

import pytest
from httpx import AsyncClient

from document_store.services.identity_migration import rehash_identities
from registry.models.entry import RegistryEntry
from registry.services.hash import HashService

NS = "wip"


async def _create(client: AsyncClient, auth_headers: dict, template: str, data: dict) -> dict:
    response = await client.post(
        "/api/document-store/documents", headers=auth_headers,
        json=[{"namespace": NS, "template_id": template, "data": data}],
    )
    assert response.status_code == 200, response.text
    return response.json()["results"][0]


async def _identity_synonym(document_id: str) -> dict:
    entry = await RegistryEntry.find_one({"entry_id": document_id})
    [synonym] = [s.composite_key for s in entry.synonyms if "@template" in s.composite_key]
    return synonym


@pytest.mark.asyncio
async def test_a_tree_resolves_by_name_from_each_parents_second_child(
    client: AsyncClient, auth_headers: dict,
):
    """The case's reproduction: Germany and Asia were refused as ambiguous."""
    world = await _create(client, auth_headers, "ROOT_Q", {"name": "World"})
    europe = await _create(client, auth_headers, "NODE_Q", {"name": "Europe", "parent": "World"})
    await _create(client, auth_headers, "NODE_Q", {"name": "France", "parent": "Europe"})

    germany = await _create(client, auth_headers, "NODE_Q", {"name": "Germany", "parent": "Europe"})
    asia = await _create(client, auth_headers, "NODE_Q", {"name": "Asia", "parent": "World"})

    assert germany["status"] == "created", germany
    assert asia["status"] == "created", asia
    assert await _identity_synonym(europe["document_id"]) == {
        "@template": "NODE_Q", "name": "Europe", "parent": world["document_id"],
    }


@pytest.mark.asyncio
async def test_the_rehash_pass_replaces_a_spelling_synonym(client: AsyncClient, auth_headers: dict):
    """An entry written before holds the parent's name in its synonym; the
    pass gives it the parent's id, and the name has one bearer again."""
    await _create(client, auth_headers, "ROOT_Q", {"name": "Earth"})
    europe = await _create(client, auth_headers, "NODE_Q", {"name": "Europa", "parent": "Earth"})
    france = await _create(client, auth_headers, "NODE_Q", {"name": "Frankreich", "parent": "Europa"})
    entry = await RegistryEntry.find_one({"entry_id": france["document_id"]})
    for synonym in entry.synonyms:
        if "@template" in synonym.composite_key:
            synonym.composite_key = {**synonym.composite_key, "parent": "Europa"}
            synonym.composite_key_hash = HashService.compute_composite_key_hash(
                synonym.composite_key)
    entry.rebuild_search_values()
    await entry.save()
    refused = await _create(client, auth_headers, "NODE_Q", {"name": "Spanien", "parent": "Europa"})
    assert refused["error_code"] == "validation_failed", refused

    report = await rehash_identities(NS, dry_run=False, template_values=["NODE_Q"])

    assert report.synonyms_replaced == 1 and report.synonyms_failed == 0
    assert await _identity_synonym(france["document_id"]) == {
        "@template": "NODE_Q", "name": "Frankreich", "parent": europe["document_id"],
    }
    spain = await _create(client, auth_headers, "NODE_Q", {"name": "Spanien", "parent": "Europa"})
    assert spain["status"] == "created", spain
