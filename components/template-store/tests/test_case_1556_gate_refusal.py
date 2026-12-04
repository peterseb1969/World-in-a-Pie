"""A namespace lookup the Registry refused is a refusal of the template write.

Both template-store gates used to report every failed lookup as the Registry
outage. An outage (the Registry did not answer, or the connection failed)
still raises RegistryUnavailableError, which the write latches for the rest of
its batch; a lookup the Registry refused raises TemplateError with
error_code registry_error and no outage rule.
"""

from __future__ import annotations

import httpx
import pytest

from template_store.services import inbound_gate as ig
from template_store.services import template_service as ts
from template_store.services.errors import TemplateError, error_fields
from template_store.services.inbound_gate import InboundGate
from template_store.services.reference_validator import RegistryUnavailableError
from template_store.services.registry_client import RegistryError
from template_store.services.template_service import TemplateService


class _Lookup:
    def __init__(self, exc: Exception):
        self.exc = exc

    async def lookup_entry_namespaces(self, entity_ids, raise_on_error=False):
        raise self.exc


CASES = [
    (RegistryError("refused: 403"), False),
    (RegistryUnavailableError("down", "entry namespace lookup"), True),
    (httpx.ConnectError("refused"), True),
]


def _assert_class(raised: BaseException, outage: bool) -> None:
    assert isinstance(raised, RegistryUnavailableError) is outage
    fields = error_fields(raised)  # type: ignore[arg-type]
    assert fields["error_code"] == "registry_error"
    assert ((fields.get("details") or {}).get("rule") == "registry_unavailable") is outage


@pytest.mark.asyncio
@pytest.mark.parametrize(("exc", "outage"), CASES)
async def test_the_inbound_gate_keeps_refusal_and_outage_apart(monkeypatch, exc, outage):
    monkeypatch.setattr(ig, "get_registry_client", lambda: _Lookup(exc))
    with pytest.raises((TemplateError, RegistryUnavailableError)) as raised:
        await InboundGate("ns-a")._place(["e1"])
    _assert_class(raised.value, outage)


@pytest.mark.asyncio
@pytest.mark.parametrize(("exc", "outage"), CASES)
async def test_the_isolation_check_keeps_refusal_and_outage_apart(monkeypatch, exc, outage):
    monkeypatch.setattr(ts, "get_registry_client", lambda: _Lookup(exc))
    with pytest.raises((TemplateError, RegistryUnavailableError)) as raised:
        await TemplateService._check_reference_isolation("ns-a", ["t1"], [])
    _assert_class(raised.value, outage)


class _Namespace:
    def __init__(self, exc: Exception):
        self.exc = exc

    async def get_namespace(self, namespace):
        raise self.exc


@pytest.mark.asyncio
@pytest.mark.parametrize(("exc", "outage"), CASES[:2])
async def test_the_isolation_settings_read_keeps_refusal_and_outage_apart(exc, outage):
    from template_store.services.reference_validator import ReferenceValidator

    validator = ReferenceValidator()
    validator._registry = _Namespace(exc)  # type: ignore[assignment]
    with pytest.raises((TemplateError, RegistryUnavailableError)) as raised:
        await validator._get_namespace("ns-a")
    _assert_class(raised.value, outage)
