"""A Registry that refused is a refusal; one that could not answer is the outage.

- The primary-key lookup reads a 5xx, a 429 or a transport failure as the
  outage, and a 4xx or a row refusing the item as a refusal (RegistryError).
- The isolation gates keep the outage class for an outage and a refusal for a
  refusal: a per-item answer carries details.rule registry_unavailable only
  for the outage.
- Inline synonym registration reads a row coding the Registry's own failure as
  the outage in either conflict mode, never as a conflict or a warning.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from document_store.services import document_service as ds
from document_store.services import inbound_gate as ig
from document_store.services.document_service import DocumentService
from document_store.services.errors import error_fields
from document_store.services.reference_validator import ReferenceValidator
from wip_auth.registry_client import RegistryError, RegistryUnavailableError

from .test_business_key_outage import _client, registry_answers  # noqa: F401

# -- the primary-key lookup -------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 403, 422])
async def test_a_4xx_on_the_key_lookup_is_a_refusal(registry_answers, status):  # noqa: F811
    registry_answers["answer"] = httpx.Response(status, text="no")
    with pytest.raises(RegistryError) as raised:
        await _client().lookup_document_by_primary_key("ns", "T1", "h")
    assert not isinstance(raised.value, RegistryUnavailableError)


@pytest.mark.asyncio
async def test_a_429_on_the_key_lookup_is_the_outage(registry_answers):  # noqa: F811
    registry_answers["answer"] = httpx.Response(429, text="slow down")
    with pytest.raises(RegistryUnavailableError):
        await _client().lookup_document_by_primary_key("ns", "T1", "h")


@pytest.mark.asyncio
@pytest.mark.parametrize(("code", "outage"), [
    ("internal_error", True), (None, True), ("not_found", False), ("invalid_key", False),
])
async def test_an_error_row_is_read_by_its_code(registry_answers, code, outage):  # noqa: F811
    row: dict[str, Any] = {"status": "error", "error": "x"}
    if code:
        row["error_code"] = code
    registry_answers["answer"] = httpx.Response(200, json={"results": [row]})
    with pytest.raises(RegistryError if not outage else RegistryUnavailableError) as raised:
        await _client().lookup_document_by_primary_key("ns", "T1", "h")
    assert isinstance(raised.value, RegistryUnavailableError) is outage


# -- the isolation gates -----------------------------------------------------


class _Lookup:
    def __init__(self, exc: Exception):
        self.exc = exc

    async def lookup_entry_namespaces(self, entity_ids, raise_on_error=False):
        raise self.exc


@pytest.mark.asyncio
@pytest.mark.parametrize(("exc", "outage"), [
    (RegistryError("refused: 403"), False),
    (RegistryUnavailableError("down", "entry namespace lookup"), True),
    (httpx.ConnectError("refused"), True),
])
async def test_the_reference_gate_keeps_refusal_and_outage_apart(exc, outage):
    validator = ReferenceValidator()
    validator._registry = _Lookup(exc)  # type: ignore[assignment]
    with pytest.raises((RegistryError, RegistryUnavailableError)) as raised:
        await validator._place("ns-a", ["e1"])
    assert isinstance(raised.value, RegistryUnavailableError) is outage
    fields = error_fields(raised.value)
    assert fields["error_code"] == "registry_error"
    assert ((fields.get("details") or {}).get("rule") == "registry_unavailable") is outage


@pytest.mark.asyncio
@pytest.mark.parametrize(("exc", "outage"), [
    (RegistryError("refused: 403"), False),
    (RegistryUnavailableError("down", "entry namespace lookup"), True),
    (httpx.ConnectError("refused"), True),
])
async def test_the_inbound_gate_keeps_refusal_and_outage_apart(monkeypatch, exc, outage):
    monkeypatch.setattr(ig, "get_registry_client", lambda: _Lookup(exc))
    with pytest.raises((RegistryError, RegistryUnavailableError)) as raised:
        await ig._lookup_namespace("e1")
    assert isinstance(raised.value, RegistryUnavailableError) is outage


# -- inline synonym registration ------------------------------------------------


class _Synonyms:
    def __init__(self, rows: list[dict[str, Any]]):
        self.rows = rows

    async def add_synonyms(self, **_kw):
        return self.rows


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["warn", "fail"])
async def test_an_outage_row_refuses_the_write_in_either_mode(monkeypatch, mode):
    rows = [
        {"index": 0, "status": "added"},
        {"index": 1, "status": "error", "error_code": "internal_error", "error": "write failed"},
    ]
    monkeypatch.setattr(ds, "get_registry_client", lambda: _Synonyms(rows))
    rolled_back: list[Any] = []

    async def rollback(document_id, namespace, added, is_new_entry):
        rolled_back.append(added)

    service = DocumentService()
    monkeypatch.setattr(service, "_rollback_synonym_allocation", rollback)
    warnings, fields = await service._register_inline_synonyms(
        document_id="d1", namespace="ns", synonyms=[{"a": "1"}, {"b": "2"}],
        on_synonym_conflict=mode, is_new_entry=True,
    )

    assert warnings == []
    assert fields is not None
    assert fields["error_code"] == "registry_error"
    assert fields["details"] == {"rule": "registry_unavailable"}
    assert rolled_back == [[{"a": "1"}]]


@pytest.mark.asyncio
async def test_a_refused_synonym_still_warns_in_warn_mode(monkeypatch):
    rows = [{"index": 0, "status": "error", "error_code": "synonym_conflict", "error": "taken"}]
    monkeypatch.setattr(ds, "get_registry_client", lambda: _Synonyms(rows))
    warnings, fields = await DocumentService()._register_inline_synonyms(
        document_id="d1", namespace="ns", synonyms=[{"a": "1"}],
        on_synonym_conflict="warn", is_new_entry=False,
    )
    assert fields is None and len(warnings) == 1


@pytest.mark.asyncio
async def test_a_forbidden_synonym_is_a_refusal_not_dropped(monkeypatch):
    rows = [{"index": 0, "status": "forbidden", "error": "no write on ns"}]
    monkeypatch.setattr(ds, "get_registry_client", lambda: _Synonyms(rows))
    rolled_back: list[Any] = []

    async def rollback(document_id, namespace, added, is_new_entry):
        rolled_back.append(added)

    service = DocumentService()
    monkeypatch.setattr(service, "_rollback_synonym_allocation", rollback)
    warnings, fields = await service._register_inline_synonyms(
        document_id="d1", namespace="ns", synonyms=[{"a": "1"}],
        on_synonym_conflict="fail", is_new_entry=False,
    )
    assert warnings == []
    assert fields is not None and fields["error_code"] == "synonym_conflict"
    assert rolled_back == [[]]


# -- the namespace-settings read -----------------------------------------------


class _Namespace:
    def __init__(self, exc: Exception):
        self.exc = exc

    async def get_namespace(self, namespace):
        raise self.exc


@pytest.mark.asyncio
@pytest.mark.parametrize(("exc", "outage"), [
    (RegistryError("refused: 403"), False),
    (RegistryUnavailableError("down", "namespace lookup"), True),
])
async def test_the_isolation_settings_read_keeps_refusal_and_outage_apart(exc, outage):
    validator = ReferenceValidator()
    validator._registry = _Namespace(exc)  # type: ignore[assignment]
    with pytest.raises((RegistryError, RegistryUnavailableError)) as raised:
        await validator._get_namespace("ns-a")
    assert isinstance(raised.value, RegistryUnavailableError) is outage
