"""An ambiguity's candidates are the visible ones: the stores' inbound-gate rule.

Provenance: CASE-1541. wip-auth's door helpers kept only the candidates the
caller could read, while the stores' reference doors also list candidates in
`wip` and in namespaces open to inbound references. A candidate is now listed
wherever its entity is visible to the caller: its namespace is `wip`, the
caller can read it, or it accepts references from every writer. A candidate
in a closed namespace the caller cannot read stays hidden at every door.
"""

from unittest.mock import patch

import pytest
from fastapi import HTTPException

from wip_auth.fastapi_helpers import resolve_bulk_ids, resolve_or_404
from wip_auth.identity import reset_current_identity, set_current_identity
from wip_auth.models import UserIdentity
from wip_auth.resolve import clear_resolution_cache

RESOLVE_URL = "http://localhost:8001/api/registry/entries/resolve"
ONE = "019a0000-0000-7000-8000-000000000011"
TWO = "019a0000-0000-7000-8000-000000000012"

# The caller reads 'mine' only. 'inbound' accepts references from every
# writer, 'closed' and 'locked' do not (a namespace locked for deletion is
# open to no one, whatever its setting).
SETTINGS = {
    "inbound": {"inbound_references": "open"},
    "closed": {"inbound_references": "closed"},
    "locked": {"inbound_references": "open", "status": "locked"},
}


@pytest.fixture(autouse=True)
def caller(monkeypatch):
    monkeypatch.setenv("REGISTRY_API_KEY", "test-key")
    clear_resolution_cache()

    async def permission(_identity, namespace):
        return "read" if namespace == "mine" else "none"

    async def settings(namespace, **_kw):
        return SETTINGS.get(namespace)

    token = set_current_identity(UserIdentity(user_id="u", username="u", auth_method="api_key"))
    with patch("wip_auth.permissions.resolve_permission", side_effect=permission), \
            patch("wip_auth.fastapi_helpers.namespace_settings", side_effect=settings):
        yield
    reset_current_identity(token)
    clear_resolution_cache()


def _answer(httpx_mock, first: str, second: str) -> None:
    httpx_mock.add_response(url=RESOLVE_URL, is_reusable=True, json={"results": [{
        "status": "ambiguous", "entry_id": None, "candidates": [
            {"entry_id": ONE, "namespace": first, "entity_type": "templates", "matched_via": "synonym"},
            {"entry_id": TWO, "namespace": second, "entity_type": "templates", "matched_via": "synonym"},
        ],
    }]})


@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["wip", "inbound"])
async def test_a_single_door_lists_a_bearer_open_to_every_writer(httpx_mock, namespace):
    _answer(httpx_mock, namespace, "closed")
    with pytest.raises(HTTPException) as caught:
        await resolve_or_404("COLOR", "template", "mine")
    assert caught.value.status_code == 409
    assert [c["entry_id"] for c in caught.value.detail["candidates"]] == [ONE]
    assert TWO not in str(caught.value.detail)


@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["wip", "inbound"])
async def test_the_bulk_door_lists_a_bearer_open_to_every_writer(httpx_mock, namespace):
    _answer(httpx_mock, namespace, "closed")
    items = [{"template_id": "COLOR"}]
    ambiguous = await resolve_bulk_ids(items, "template_id", "template", "mine", bypass_cache=True)
    assert [c["entry_id"] for c in ambiguous[0].error.candidates] == [ONE]


@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["closed", "locked", "unknown"])
async def test_a_bearer_closed_to_the_caller_is_listed_at_no_door(httpx_mock, namespace):
    _answer(httpx_mock, namespace, namespace)
    with pytest.raises(HTTPException) as caught:
        await resolve_or_404("COLOR", "template", "mine")
    assert caught.value.status_code == 404
    items = [{"template_id": "COLOR"}]
    assert await resolve_bulk_ids(items, "template_id", "template", "mine", bypass_cache=True) == {}
