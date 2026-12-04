"""namespace_settings caches nothing from a lookup the cache was flushed
during.

Provenance: CASE-1548 (11f4fe29 R4). entity_namespace already refused to
write a lookup's answer back when the cache epoch moved while it ran;
namespace_settings wrote unconditionally, so a lookup in flight when a
namespace was deleted re-cached the record the flush had just dropped, and
it was served for up to 5 seconds.
"""

from __future__ import annotations

import httpx
import pytest

from wip_auth import resolve


class _Client:
    """Answers a namespace record; ``during`` runs while the request is out."""

    def __init__(self, during=None):
        self.during = during
        self.calls = 0

    async def get(self, url, headers=None):
        self.calls += 1
        if self.during:
            self.during()
        return httpx.Response(200, json={"prefix": "ns", "inbound_references": "open"},
                              request=httpx.Request("GET", url))


@pytest.fixture(autouse=True)
def registry(monkeypatch):
    monkeypatch.setenv("REGISTRY_API_KEY", "test-key")
    resolve.clear_resolution_cache()
    yield
    resolve.clear_resolution_cache()


@pytest.mark.asyncio
@pytest.mark.parametrize("flush", [
    resolve.clear_resolution_cache,
    lambda: resolve.forget_resolutions(["some-entity"]),
])
async def test_a_lookup_the_cache_was_flushed_during_is_not_cached(monkeypatch, flush):
    client = _Client(during=flush)
    monkeypatch.setattr(resolve, "_get_resolve_client", lambda: client)

    assert (await resolve.namespace_settings("ns"))["inbound_references"] == "open"
    assert "ns" not in resolve._settings_by_prefix
    await resolve.namespace_settings("ns")
    assert client.calls == 2, "the second read was answered from a stale cache entry"


@pytest.mark.asyncio
async def test_an_undisturbed_lookup_is_cached(monkeypatch):
    client = _Client()
    monkeypatch.setattr(resolve, "_get_resolve_client", lambda: client)

    await resolve.namespace_settings("ns")
    await resolve.namespace_settings("ns")
    assert client.calls == 1
