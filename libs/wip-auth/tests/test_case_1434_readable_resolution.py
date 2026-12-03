"""A filter or traversal parameter naming an entity hidden from the caller
answers exactly as one naming nothing (resolve_or_404's ``readable``).

Provenance: CASE-1434. The Registry resolves with the service's access, so a
door that only selects what the caller reads resolved a hidden entity to its
id, filtered by it and answered an empty page, where an unknown one got a 404.
Hidden is the inbound gate's rule: the caller cannot read the entity's
namespace, and the namespace does not accept references from every writer.
The namespace is the entity's own, never read off the identifier: a
canonical id names no namespace.
"""

import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import HTTPException

from wip_auth.fastapi_helpers import resolve_or_404, resolve_term_by_fields_or_404
from wip_auth.identity import reset_current_identity, set_current_identity
from wip_auth.models import UserIdentity
from wip_auth.resolve import (
    clear_resolution_cache,
    entity_namespace,
    forget_resolutions,
    namespace_settings,
    set_resolve_transport,
)

HIDDEN = "019a0000-0000-7000-8000-000000001434"
UNKNOWN = "019a0000-0000-7000-8000-00000000dead"
CLOSED = {"inbound_references": "closed", "status": "active"}
OPEN = {"inbound_references": "open", "status": "active"}


@pytest.fixture(autouse=True)
def caller(monkeypatch):
    """An authenticated caller who can read 'mine' and nothing else."""
    monkeypatch.setenv("REGISTRY_API_KEY", "test-key")
    clear_resolution_cache()

    async def permission(_identity, namespace):
        return "read" if namespace == "mine" else "none"

    token = set_current_identity(UserIdentity(user_id="u", username="u", auth_method="api_key"))
    with patch("wip_auth.permissions.resolve_permission", side_effect=permission):
        yield
    reset_current_identity(token)
    clear_resolution_cache()


async def _resolve(home: str | None, settings: dict | None = CLOSED, *, readable: bool = True):
    """resolve_or_404 for an id the Registry resolves, living in ``home``."""
    lookup = AsyncMock(return_value=home)
    with patch("wip_auth.fastapi_helpers.resolve_entity_id", AsyncMock(return_value=HIDDEN)), \
            patch("wip_auth.fastapi_helpers.entity_namespace", lookup), \
            patch("wip_auth.fastapi_helpers.namespace_settings", AsyncMock(return_value=settings)):
        result = await resolve_or_404(HIDDEN, "template", "mine", param_name="template_id", readable=readable)
    return result, lookup


async def _unknown_detail() -> str:
    from wip_auth.resolve import EntityNotFoundError

    miss = AsyncMock(side_effect=EntityNotFoundError(UNKNOWN, "template", "mine"))
    with patch("wip_auth.fastapi_helpers.resolve_entity_id", miss), pytest.raises(HTTPException) as unknown:
        await resolve_or_404(UNKNOWN, "template", "mine", param_name="template_id", readable=True)
    assert unknown.value.status_code == 404
    return str(unknown.value.detail)


@pytest.mark.asyncio
async def test_a_hidden_entity_answers_as_an_unknown_one():
    with pytest.raises(HTTPException) as hidden:
        await _resolve("theirs", CLOSED)
    assert hidden.value.status_code == 404
    assert str(hidden.value.detail).replace(HIDDEN, "<id>") == (await _unknown_detail()).replace(UNKNOWN, "<id>")


@pytest.mark.asyncio
@pytest.mark.parametrize("home, settings", [
    ("mine", CLOSED),  # the caller reads it
    ("wip", CLOSED),  # 'wip' is open to every writer, whatever it says
    ("theirs", OPEN),  # open to every writer: any of them can confirm it already
])
async def test_a_visible_entity_resolves(home, settings):
    result, _ = await _resolve(home, settings)
    assert result == HIDDEN


@pytest.mark.asyncio
@pytest.mark.parametrize("home, settings", [
    ("theirs", {**OPEN, "status": "locked"}),  # a namespace being deleted is open to no one
    ("theirs", None),  # the namespace is gone
    (None, CLOSED),  # the Registry no longer holds the entry
])
async def test_an_entity_with_no_visible_home_answers_as_a_miss(home, settings):
    with pytest.raises(HTTPException) as hidden:
        await _resolve(home, settings)
    assert hidden.value.status_code == 404


@pytest.mark.asyncio
async def test_without_readable_nothing_more_is_asked():
    result, lookup = await _resolve("theirs", CLOSED, readable=False)
    assert result == HIDDEN
    lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_internal_call_is_not_gated():
    token = set_current_identity(None)
    try:
        result, lookup = await _resolve("theirs", CLOSED)
    finally:
        reset_current_identity(token)
    assert result == HIDDEN
    lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_hidden_term_in_field_form_answers_as_a_miss():
    with patch("wip_auth.fastapi_helpers.resolve_term_by_fields", AsyncMock(return_value=HIDDEN)), \
            patch("wip_auth.fastapi_helpers.entity_namespace", AsyncMock(return_value="theirs")), \
            patch("wip_auth.fastapi_helpers.namespace_settings", AsyncMock(return_value=CLOSED)), \
            pytest.raises(HTTPException) as hidden:
        await resolve_term_by_fields_or_404("a", "theirs:COLORS", "mine", param_name="term_id", readable=True)
    assert hidden.value.status_code == 404
    assert "Could not resolve term_id value 'a'" in str(hidden.value.detail)


# ---- The two Registry reads behind it ----


def _registry(answers: dict[str, httpx.Response], seen: list[str]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url.path}")
        return answers[request.url.path]
    return httpx.MockTransport(handler)


@pytest.fixture
def registry():
    seen: list[str] = []
    answers: dict[str, httpx.Response] = {}
    set_resolve_transport(_registry(answers, seen))
    yield answers, seen
    set_resolve_transport(None)


def _lookup(**hit) -> httpx.Response:
    return httpx.Response(200, json={"results": [{"index": 0, **hit}]})


@pytest.mark.asyncio
async def test_entity_namespace_reads_the_entry_and_caches_it(registry):
    answers, seen = registry
    answers["/api/registry/entries/lookup/by-id"] = _lookup(
        status="found", entry_id=HIDDEN, namespace="theirs", matched_via="entry_id",
    )
    assert await entity_namespace(HIDDEN, "template") == "theirs"
    assert await entity_namespace(HIDDEN, "template") == "theirs"
    assert seen == ["POST /api/registry/entries/lookup/by-id"]  # the second read is cached
    forget_resolutions([HIDDEN])  # the entity's names changed: ask again
    await entity_namespace(HIDDEN, "template")
    assert len(seen) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("hit", [
    {"status": "not_found"},
    {"status": "found", "entry_id": "other", "namespace": "theirs", "matched_via": "composite_key_value"},
])
async def test_entity_namespace_counts_only_the_exact_entry(registry, hit):
    answers, _ = registry
    answers["/api/registry/entries/lookup/by-id"] = _lookup(**hit)
    assert await entity_namespace(HIDDEN, "template") is None


@pytest.mark.asyncio
async def test_an_outage_is_never_an_answer(registry):
    from wip_auth.registry_client import RegistryUnavailableError

    answers, _ = registry
    answers["/api/registry/entries/lookup/by-id"] = httpx.Response(503)
    answers["/api/registry/namespaces/theirs"] = httpx.Response(503)
    with pytest.raises(RegistryUnavailableError):
        await entity_namespace(HIDDEN, "template")
    with pytest.raises(RegistryUnavailableError):
        await namespace_settings("theirs")


@pytest.mark.asyncio
async def test_namespace_settings_reads_the_record(registry):
    answers, _ = registry
    answers["/api/registry/namespaces/theirs"] = httpx.Response(200, content=json.dumps(OPEN))
    answers["/api/registry/namespaces/gone"] = httpx.Response(404)
    assert await namespace_settings("theirs") == OPEN
    assert await namespace_settings("gone") is None
